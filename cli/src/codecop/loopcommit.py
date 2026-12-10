"""SQLite: one commit per item of a loop, against the same writes inside one transaction.

SQLite commits every statement that runs outside a transaction: a loop of N writes is N commits, each one a journal or
WAL write and a sync. A write loop (`per_item_write`, loopwrites.py) whose engine is SQLite is planned and run here
instead of by a batching rule: no statement is rewritten, so every kind of write qualifies (an UPDATE whose values
differ per item too).

Is the loop in a transaction already? Read from the code (Rust: rusqlite, sqlx; Go: database/sql, sqlx, gorm; Node:
better-sqlite3 and other drivers; a loop in another language stays `write_loop_engine_not_run`): the loop's function
opens one before the loop and has not ended it at that block's level (`.transaction()`, `.savepoint()`, `BeginTx`, a
`BEGIN` it executes), holds the loop inside the function it hands to one (`db.transaction(() => ..)`,
`db.Transaction(func(tx) ..)`), holds a guard it commits after the loop (`let w = self.begin_write()?; .. w.commit()?`),
takes a transaction (`Transaction`, `*sql.Tx`), or hands `tx` to what it calls; else every caller is read the same
way, up to MAX_DEPTH calls up. A callback handed to other code (a route handler, a goroutine) runs where that code
calls it: in a transaction only when that code opens one. Every caller in a transaction: nothing to fix. A caller
that could not be read: not judged, never guessed.

Measured on a copy of the sandbox's tables (a window of SCRATCH_ROWS rows each) in a scratch file, with the journal mode and `synchronous` the repository
sets (SQLite's defaults, DELETE and FULL, when it sets none): the loop's N statements each in its own commit, then the
same N statements between BEGIN and COMMIT, each on a fresh copy. Pages written to the file (SQLITE_DBSTATUS_CACHE_WRITE:
exact, the same on every machine) and wall time (this machine's disk; shown). Same result means the same rows in every
table the statement writes, read back from both copies.

Fixed only when the rows are the same, at most half the pages are written and the time is no higher beyond the noise
(pages decide: they are exact; a commit's cost in time depends on the disk and on whether its sync is honoured). A loop that does
file or network work between its writes (in Node: awaits anything) is never a win: one transaction would hold the write
lock across that work.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import sqlite3
import time

DB_CACHE_WRITE = 9      # sqlite3_db_status: pages written to the file (sqlite3.h)
SCRATCH_ROWS = 20000    # rows of each table copied to the scratch file: a commit's cost does not grow with the table
MIN_PAGES_RATIO = 2     # one transaction must write at most half the pages of the per-item commits
REASONS = {
    "fixed": ("write_commit_verified",),
    "blocked": ("write_commit_holds_lock",),
    "not_judged": ("write_loop_transaction_not_known", "write_loop_transaction_per_item"),
    "nothing_to_gain": ("write_loop_one_transaction", "write_commit_no_gain"),
}
NEXT_STEP = {
    "write_commit_verified": "wrap_the_loop_in_one_transaction",
    "write_commit_holds_lock": "read_the_loop_by_hand",
    "write_loop_transaction_not_known": "read_the_loop_by_hand",
    "write_loop_transaction_per_item": "read_the_loop_by_hand",
    "write_loop_one_transaction": "none",
    "write_commit_no_gain": "none",
}
WORDS = {
    "write_commit_verified": "Fixed: the loop's writes inside one transaction leave the same rows as one commit per item did, "
                             "with fewer pages written and no more time",
    "write_commit_holds_lock": "Needs another fix: one transaction leaves the same rows and writes fewer pages, but the loop does "
                               "file or network work between its writes, and the transaction would hold the write lock across it",
    "write_loop_transaction_not_known": "Not judged: whether the loop already runs inside a transaction could not be read from the code",
    "write_loop_transaction_per_item": "Not judged: each item of the loop runs in a transaction of its own (what is atomic is the "
                                       "code's choice); one transaction around the loop was not measured",
    "write_loop_one_transaction": "Nothing to fix: the loop's writes already run inside one transaction",
    "write_commit_no_gain": "Nothing to fix: measured, one transaction around the loop does not halve the pages written, or takes more time",
}

# ---------------------------------------------------------------------------- is the loop inside a transaction

LANG_EXT = {"rust": (".rs",), "go": (".go",), "node": (".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs")}
QUOTES = {"rust": '"', "go": "\"'`", "node": "\"'`"}
MULTILINE = {"rust": '"', "go": "`", "node": "`"}      # the string literal that may run over several lines
SKIP_DIRS = ("target", "node_modules", "vendor", "dist", "build", "coverage")
TX_NAME = r"(?:tx|txn|trx|trans|transaction|savepoint|sp)"
_SQL_OPEN = r"[\"'`]\s*(?:BEGIN|SAVEPOINT)\b(?!:)"
_HELPER = r"\b\w*(?:[Tt]ransaction|[Ss]avepoint|[Ww]ithTx|[Ii]nTx|with_tx|in_tx|[Aa]tomic)\w*\s*\("
OPENS = {
    "rust": re.compile(r"\.\s*(?:transaction|unchecked_transaction|transaction_with_behavior|savepoint|savepoint_with_name|begin|begin_with)\s*\("
                       r"|\"\s*(?:BEGIN|SAVEPOINT)\b|\b\w*(?:transaction|savepoint|with_tx|in_tx|atomic)\w*\s*\(", re.I),
    "go": re.compile(rf"\.\s*(?:Begin|BeginTx|Beginx|BeginTxx|MustBegin|MustBeginTx|Transaction|RunInTx)\s*\(|{_SQL_OPEN}|{_HELPER}"),
    "node": re.compile(rf"\.\s*(?:transaction|beginTransaction|begin)\s*\(|{_SQL_OPEN}|{_HELPER}"),
}
CLOSES = re.compile(r"\.\s*(?:[Cc]ommit|[Rr]ollback)\s*\(|[\"'`]\s*(?:COMMIT|END|ROLLBACK)\b")
SIG_TX = {          # the function takes a transaction
    "rust": re.compile(r"\bTransaction\b|\bSavepoint\b"),
    "go": re.compile(r"\bTxx?\b|\b(?:tx|txn)\s+\*gorm\.DB\b"),
    "node": re.compile(r"[(,]\s*(?:tx|txn|trx)\s*[:,)?]"),
}
BODY_TX = {         # the writes go through a transaction handle
    "rust": re.compile(rf"\bTransaction\b|\bSavepoint\b|[(,]\s*&\s*(?:mut\s+)?\*?\s*{TX_NAME}\b|[(,]\s*{TX_NAME}\s*[,)]"
                       rf"|\b{TX_NAME}\s*\.\s*(?:execute|execute_batch|prepare|prepare_cached|query_row)\s*\("),
    "go": re.compile(r"[(,]\s*&?(?:tx|txn|trx|dbtx)\s*[,)]|\b(?:tx|txn|trx|dbtx)\s*\.\s*\w+\s*\("),
    "node": re.compile(r"[(,]\s*(?:tx|txn|trx)\s*[,)]|\b(?:tx|txn|trx)\s*\.\s*\w+\s*\("),
}
GUARD = {           # a name bound before the loop that is committed after it (`let w = self.begin_write()?; .. w.commit()`)
    "rust": re.compile(r"\blet\s+(?:mut\s+)?(\w+)\s*(?::[^=;]+)?="),
    "go": re.compile(r"^\s*(\w+)\s*(?:,\s*\w+\s*)?:?=(?!=)"),
    "node": re.compile(r"\b(?:const|let|var)\s+(\w+)\s*(?::[^=]+)?=(?!=)"),
}
FN_LINE = {
    "rust": re.compile(r"^\s*(?:pub(?:\s*\([^)]*\))?\s+)?(?:const\s+)?(?:async\s+)?(?:unsafe\s+)?fn\s+(\w+)"),
    "go": re.compile(r"^\s*func\s+(?:\([^)]*\)\s*)?(\w+)\s*(?:\[[^\]]*\]\s*)?\(|^\s*(\w+)\s*:?=\s*func\s*\("),
    "node": re.compile(
        r"^\s*(?:export\s+(?:default\s+)?)?(?:declare\s+)?(?:async\s+)?function\s*\*?\s*(\w+)"
        r"|^\s*(?:export\s+)?(?:const|let|var)\s+(\w+)\s*(?::[^=]+)?=\s*(?:async\s+)?(?:function\b|\((?:[^()]*\)\s*(?::[^=]+)?=>|\s*$)|\w+\s*=>)"
        r"|^\s*(?:(?:public|private|protected|static|async|override|readonly|get|set)\s+)*"
        r"(?!(?:if|for|while|switch|catch|return|function|else|do|try|with|new|await|typeof|super|this)\b)"
        r"(\w+)\s*(?:<[^>]*>)?\s*\([^()]*(?:\([^()]*\)[^()]*)*\)\s*(?::\s*[^={;]+)?\{\s*$"),
}
ANON = {            # a function literal inside another function: a callback, a task
    "go": re.compile(r"\bfunc\s*\([^)]*\)[^{]*\{"),
    "node": re.compile(r"=>\s*\{|\bfunction\s*\w*\s*\([^)]*\)[^{]*\{"),
}
ARROW_PARAMS = re.compile(r"\s*(?:async\s*)?(?:\([^()]*(?:\([^()]*\)[^()]*)*\)|\w+)\s*(?::\s*[^=()]+)?\s*$")     # `async (req, res): T `
ANON_INLINE = {"go": re.compile(r"\bfunc\s*\([^)]*\)"), "node": re.compile(r"=>")}
CLOSURE = {"rust": re.compile(r"\|[^|]*\|"), "go": re.compile(r"\bfunc\s*\("), "node": re.compile(r"=>|\bfunction\b")}
# a callback that runs where it is written (an array method, a deferred call): its callers are the function's callers
IN_PLACE = {"go": re.compile(r"\bdefer\s+$|\b(?:sort|slices)\.\w+\s*\([^()]*$"),
            "node": re.compile(r"\.(?:forEach|map|flatMap|filter|reduce|reduceRight|some|every|find|findIndex|sort)\s*\([^()]*$")}
# `.send()` with no argument sends a built request (reqwest, blocking or not); a channel's `send(x)` takes one
OTHER_WORK = {
    "rust": re.compile(r"\bstd::fs::|\bfs::\w+\s*\(|\btokio::fs::|\bFile::(?:open|create)\b|\breqwest\b|\.send\(\)|\bCommand::new\b"
                       r"|\bstd::thread::sleep\b|\bsleep\s*\("),
    "go": re.compile(r"\bos\.(?:Open\w*|Create\w*|ReadFile|WriteFile|ReadDir|Remove\w*|Rename|Mkdir\w*)\s*\(|\bhttp\.(?:Get|Post|PostForm|Head|NewRequest\w*)\s*\("
                     r"|\.Do\s*\(\s*req\b|\bexec\.Command\w*\s*\(|\btime\.Sleep\s*\(|\bnet\.Dial\w*\s*\("),
    "node": re.compile(r"\bfetch\s*\(|\baxios\b|\bfs\.\w+\s*\(|\bfsp\.\w+\s*\(|\b(?:readFile|writeFile|appendFile)(?:Sync)?\s*\("
                       r"|\b(?:execSync|spawnSync|execFileSync|execFile|spawn)\s*\(|\bhttps?\.(?:get|request)\s*\("),
}
# Node: an `await` in the loop is other work between its writes (better-sqlite3's db.transaction takes no async function;
# a BEGIN held across it would stay open while other requests run on the same connection)
AWAITS = re.compile(r"\bawait\b")
TEST_FILE = {
    "rust": re.compile(r"(^|/)(tests?|benches|examples)/|(^|/)tests?(_\w+)?\.rs$|_tests?\.rs$"),
    "go": re.compile(r"_test\.go$|(^|/)testdata/"),
    "node": re.compile(r"\.(?:test|spec|e2e)\.[cm]?[jt]sx?$|(^|/)(?:__tests__|__mocks__|tests?|e2e|spec|fixtures)/"),
}
VOLATILE = re.compile(r"\bnow\b|current_(?:timestamp|date|time)|random|unixepoch|julianday", re.I)
MAX_DEPTH = 4
_FILES: dict[tuple, dict[str, tuple[list[str], list[str]]]] = {}
_CALLERS: dict[tuple, tuple] = {}


def lang_of(rel: str) -> str:
    if rel.endswith(".d.ts"):
        return ""
    return next((k for k, ext in LANG_EXT.items() if rel.endswith(ext)), "")


def _strip(lines: list[str], lang: str) -> tuple[list[str], list[str]]:
    """Per line: the text without comments, and the code: that text with string literals blanked (same columns)."""
    texts, codes = [], []
    quote, block = "", False
    for line in lines:
        t, c = [], []
        i, n = 0, len(line)
        while i < n:
            ch = line[i]
            if block:
                step = 2 if line.startswith("*/", i) else 1
                block = step == 1
                t.append(" " * step)
                c.append(" " * step)
                i += step
                continue
            if quote:
                if ch == "\\" and not (lang == "go" and quote == "`"):
                    piece = line[i:i + 2]
                    t.append(piece)
                    c.append(" " * len(piece))
                    i += 2
                    continue
                if ch == quote:
                    quote = ""
                t.append(ch)
                c.append(ch if not quote else " ")
                i += 1
                continue
            if line.startswith("//", i):
                break
            if line.startswith("/*", i):
                block = True
                t.append("  ")
                c.append("  ")
                i += 2
                continue
            if lang == "node" and ch == "/" and re.search(r"(?:^|[(,=:\[!&|?{};]|\breturn)\s*$", "".join(c)):
                m = re.match(r"/(?:\\.|\[(?:\\.|[^\]\\])*\]|[^/\\\[])+/", line[i:])     # a regex literal
                if m:
                    t.append(m.group(0))
                    c.append("/" + " " * (len(m.group(0)) - 2) + "/")
                    i += len(m.group(0))
                    continue
            if lang == "rust" and ch == "'":
                m = re.match(r"'(?:\\[^']{1,8}|[^'\\])'", line[i:])     # a char; else a lifetime
                if m:
                    t.append(m.group(0))
                    c.append("'" + " " * (len(m.group(0)) - 2) + "'")
                    i += len(m.group(0))
                    continue
            elif ch in QUOTES[lang]:
                quote = ch
            t.append(ch)
            c.append(ch)
            i += 1
        if quote and quote != MULTILINE[lang]:
            quote = ""
        texts.append("".join(t)[:n])
        codes.append("".join(c)[:n])
    return texts, codes


def _files(root, lang: str) -> dict[str, tuple[list[str], list[str]]]:
    """The repository's files of one language: path -> (text, code) lines (see _strip)."""
    key = (str(root), lang)
    if key not in _FILES:
        if _FILES and next(iter(_FILES))[0] != key[0]:
            _FILES.clear()
            _CALLERS.clear()
            _DEFS.clear()
        out: dict[str, tuple[list[str], list[str]]] = {}
        for dp, dn, fn in os.walk(root):
            dn[:] = [d for d in dn if d not in SKIP_DIRS and not d.startswith(".")]
            for f in fn:
                if lang_of(f) == lang and len(out) < 20000:
                    rel = os.path.relpath(os.path.join(dp, f), root).replace(os.sep, "/")
                    try:
                        with open(os.path.join(dp, f), encoding="utf-8", errors="replace") as fh:
                            out[rel] = _strip(fh.read().splitlines(), lang)
                    except OSError:
                        pass
        _FILES[key] = out
    return _FILES[key]


def _def_name(lang: str, code: str) -> str | None:
    m = FN_LINE[lang].match(code)
    return next((g for g in m.groups() if g), None) if m else None


def _block_end(code: list[str], start: int) -> int:
    """Index of the line that closes the brace block opened at or after `start`."""
    depth, opened, inner = 0, False, 0
    for i in range(start, len(code)):
        for ch in code[i]:
            if ch == "{":
                depth, opened = depth + 1, True
            elif ch == "}":
                depth -= 1
            elif ch in "([":
                inner += 1
            elif ch in ")]":
                inner -= 1
            elif ch == ";" and not opened and inner <= 0:
                return i        # a declaration without a body (`[u8; 32]` in a signature is not its end)
        if opened and depth <= 0:
            return i
    return len(code) - 1


def _paren_end(code: list[str], i: int, col: int) -> tuple[int, int]:
    """(line, column) of the `)` that closes the `(` at code[i][col]."""
    depth = 0
    for j in range(i, len(code)):
        for k in range(col if j == i else 0, len(code[j])):
            ch = code[j][k]
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0:
                    return j, k
    return len(code), 0


def _enclosing_fn(lang: str, code: list[str], at: int) -> tuple[int, int, str] | None:
    """(first line index, last line index, name) of the function whose body holds line index `at`. Go and Node: code
    outside any named function is read as one function with no name (module code, or a callback the file registers)."""
    for i in range(at, -1, -1):
        name = _def_name(lang, code[i])
        if name:
            end = _block_end(code, i)
            if end >= at:
                return i, end, name
    return (0, len(code) - 1, "") if lang in ("go", "node") else None


def _is_test(lang: str, rel: str, code: list[str], fn_start: int) -> bool:
    if TEST_FILE[lang].search(rel):
        return True
    if lang != "rust":
        return False
    if any(re.search(r"#\[\s*(?:\w+::)*test\b|#\[\s*rstest|#\[\s*cfg\s*\(\s*test", code[i]) for i in range(max(fn_start - 4, 0), fn_start)):
        return True
    for i in range(fn_start):       # inside a `#[cfg(test)] mod tests { .. }` block
        if re.search(r"#\[\s*cfg\s*\(\s*test\s*\)\s*\]", code[i]):
            j = next((k for k in range(i, min(i + 3, len(code))) if re.search(r"\bmod\s+\w+\s*\{", code[k])), None)
            if j is not None and _block_end(code, j) >= fn_start:
                return True
    return False


def _sig_end(code: list[str], fn: tuple[int, int, str]) -> int:
    start, end, name = fn
    if not name:
        return start
    return next((i for i in range(start, min(end, start + 40) + 1) if "{" in code[i]), start)


def _opener_around(lang: str, src, lo: int, first: int, last: int, col: int | None) -> str:
    """A call that opens a transaction and holds the loop (col None) or the call at (first, col) in its arguments:
    `db.transaction(() => { .. })`, `db.Transaction(func(tx *gorm.DB) error { .. })`, `savepoint(conn, |sp| { .. })`."""
    text, code = src
    for i in range(lo, first + 1):
        if (i == first and col is None) or _def_name(lang, code[i]):
            continue
        for m in OPENS[lang].finditer(text[i][:col] if i == first else text[i]):
            if not m.group(0).endswith("("):
                continue
            end = _paren_end(code, i, m.end() - 1)
            if (col is None and end[0] >= last and end[0] > first) or (col is not None and end > (first, col)):
                return f"line {i + 1}: {text[i].strip()[:80]}"
    return ""


def _guard_open(lang: str, src, lo: int, first: int) -> str:
    """A transaction opened before line `first` in an enclosing block and not committed or rolled back before it at
    that block's level (a rollback in an error branch, or a deferred one, is not the end of it)."""
    text, code = src
    depth, opened, at = 0, "", 0
    for i in range(lo, first):
        if opened and depth < at:
            opened = ""
        t = text[i]
        if not _def_name(lang, code[i]):
            if opened and depth <= at and CLOSES.search(t) and not re.match(r"\s*defer\b", t):
                opened = ""
            else:
                for m in OPENS[lang].finditer(t):
                    if m.group(0).endswith("("):
                        e = _paren_end(code, i, m.end() - 1)
                        args = " ".join(code[j] for j in range(i, min(e[0], len(code) - 1) + 1))
                        if e[0] < first and CLOSURE[lang].search(args[m.end():]):
                            continue        # a closure handed to it, which has run before the loop
                        if lang == "node" and e[0] < first and args[m.end():].strip()[:1] not in (")", ""):
                            continue        # `db.transaction(fn)` makes a function; only `await knex.transaction()` opens one
                    opened, at = f"line {i + 1}: {t.strip()[:80]}", depth
                    break
        depth += code[i].count("{") - code[i].count("}")
    return opened if opened and depth >= at else ""


def _own_transaction(lang: str, src, fn: tuple[int, int, str], first: int, last: int, col: int | None = None) -> str:
    """Why lines [first, last] of the function (or the call at (first, col)) run inside a transaction, by the
    function's own text; "" when nothing says so."""
    text, code = src
    start, end, name = fn
    sig_end = _sig_end(code, fn)
    if name and SIG_TX[lang].search(" ".join(code[start:sig_end + 1])):
        return f"line {start + 1}: the function takes a transaction"
    why = _opener_around(lang, src, sig_end, first, last, col) or _guard_open(lang, src, sig_end, first)
    if why:
        return why
    after = "\n".join(code[last + 1:end + 1])
    for i in range(sig_end, first):
        m = GUARD[lang].search(code[i])
        if m and re.search(rf"\b{re.escape(m.group(1))}\s*\.\s*[Cc]ommit\s*\(", after):
            return f"line {i + 1}: `{m.group(1)}` is committed after the loop"
    body = " ".join(code[first:last + 1])
    if BODY_TX[lang].search(body):
        return f"line {first + 1}: the writes go through a transaction handle"
    return ""


def _callers(lang: str, files, rel: str, name: str, owner: str) -> tuple[list[tuple[str, int, int]], str]:
    """Call sites of the function outside tests: (file, line index, column). The second value says why they could
    not be told apart."""
    key = (lang, rel, name, owner)
    if key not in _CALLERS:
        _CALLERS[key] = _find_callers(lang, files, rel, name, owner)
    return _CALLERS[key]


def _find_callers(lang: str, files, rel: str, name: str, owner: str) -> tuple[list[tuple[str, int, int]], str]:
    defs = [f for f, (_t, code) in files.items() if not TEST_FILE[lang].search(f) and any(_def_name(lang, x) == name for x in code)]
    mods = set(rel[:-3].split("/")) | {owner, "self", "Self", "super", "crate"}     # a parent module may re-export it
    unclear = ""
    if lang == "rust":
        call = re.compile(rf"(?<![\w])(?:(\w+)\s*::\s*)?(\.\s*)?{re.escape(name)}\s*(?:::\s*<[^()]*>\s*)?\(")
    else:
        call = re.compile(rf"(?<![\w$])()(\.\s*)?{re.escape(name)}\s*(?:<[^()]*>\s*)?\(")
        # an argument (`db.transaction(writeAll)`, `items.forEach(save)`), not a test of a property (`if (hooks.save)`)
        value = re.compile(rf"(?:,|(?<!\bif\s)(?<!\bif)(?<!while\s)(?<!while)\()\s*(?:this\.|[\w.]+\.)?{re.escape(name)}\s*[,)]")
    stem = rel.rsplit("/", 1)[-1].split(".")[0]
    imports = re.compile(rf"from\s+['\"][^'\"]*\b{re.escape(stem)}(?:\.[cm]?[jt]s)?['\"]|import\(\s*['\"][^'\"]*\b{re.escape(stem)}\b")

    def reaches(f: str, code: list[str]) -> bool:
        """Can a bare `name` in file f be this function: its own file, its Go package, a Node file that imports it."""
        if f == rel or lang == "rust":
            return True
        if lang == "go":
            return f.rsplit("/", 1)[0] == rel.rsplit("/", 1)[0]
        return bool(imports.search("\n".join(files[f][0])))
    out = []
    for f, (_t, code) in files.items():
        for i, text in enumerate(code):
            if name not in text or _def_name(lang, text):
                continue
            if lang != "rust" and not TEST_FILE[lang].search(f):
                v = value.search(text)
                if v and reaches(f, code):
                    return [], f"`{name}` is handed to other code as a value ({f}:{i + 1})"
            for m in call.finditer(text):
                qual, dot = m.group(1) or None, m.group(2)
                if lang == "rust" and re.search(r"\bfn\s+$", text[:m.start()]):
                    continue
                if len(defs) > 1:
                    if dot:
                        return [], f"`{name}` is a method name defined in {len(defs)} files"
                    if lang != "rust" and not reaches(f, code):
                        continue        # another Go package cannot call it unqualified; a Node file that does not import it
                    if lang == "rust" and qual is None and f != rel:
                        continue
                    if qual is not None and qual not in mods and f != rel:
                        unclear = f"`{name}` is defined in {len(defs)} files and a call to it could not be told apart"
                        continue
                if lang == "rust" and re.search(r"\|[^|]*\|[^|]*$", text[:m.start()]):
                    return [], f"`{name}` is called from a closure handed to other code ({f}:{i + 1})"
                out.append((f, i, m.start()))
    return out, ("" if out else unclear)


def _handed_to(lang: str, code: list[str], fn: tuple[int, int, str], at: int, col: int | None) -> tuple[int, str] | None:
    """(line index, the code before it) of the innermost function literal within `fn` that holds line `at` (or the
    call at (at, col)) and is handed to other code; None when there is none or it runs in place (IN_PLACE)."""
    if lang not in ANON:
        return None
    def heads():
        if col is not None:
            hit = list(ANON_INLINE[lang].finditer(code[at][:col]))
            if hit:
                yield at, code[at][:hit[-1].start()]
        for i in range(at - 1 if col is not None else at, fn[0], -1):
            if _def_name(lang, code[i]):
                continue
            hit = list(ANON[lang].finditer(code[i]))
            if hit and _block_end(code, i) >= at:
                yield i, code[i][:hit[-1].start()]
    for i, head in heads():         # innermost first; one that runs in place hands on to the one around it
        head = ARROW_PARAMS.sub("", head) if lang == "node" else head
        if not IN_PLACE[lang].search(head):
            return i, head
    return None


def _spawned_closure(lang: str, code: list[str], fn: tuple[int, int, str], at: int) -> int | None:
    """Line index of the innermost closure handed to a spawn (`thread::spawn(move || {`, `tokio::spawn(async move {`,
    `spawn_blocking(move || ..)`) within `fn` that holds line index `at`; None when there is none. Go and Node: see _handed_to."""
    if lang != "rust":
        return None
    for i in range(at, fn[0], -1):
        if SPAWN.search(code[i]) and _block_end(code, i) >= at:
            return i
    return None


def transaction_scope(root, loop: dict) -> tuple[str, str]:
    """("yes" | "no" | "unknown", evidence) for the loop at `loop["file"]:loop["line"]` of a Rust, Go or Node file."""
    rel, line = loop.get("file") or "", int(loop.get("line") or 0)
    lang = lang_of(rel)
    if not root or not lang:
        return "unknown", "not a language read here"
    files = _files(root, lang)
    src = files.get(rel)
    if not src or not (1 <= line <= len(src[0])):
        return "unknown", "the loop's file could not be read"
    first = line - 1
    last = _block_end(src[1], first)
    fn = _enclosing_fn(lang, src[1], first)
    if fn is None:
        return "unknown", "the loop's function could not be read"
    seen: set[tuple[str, int]] = set()

    def walk(rel: str, src, fn: tuple[int, int, str], first: int, last: int, col: int | None, depth: int) -> tuple[str, str]:
        code = src[1]
        spawned = _spawned_closure(lang, code, fn, first)
        if spawned is not None:
            # a closure handed to a thread or a task runs on its own: it is the whole function for this question, and
            # what calls the function around it cannot hand it a transaction
            sfn = (spawned, _block_end(code, spawned), fn[2])
            why = _own_transaction(lang, src, sfn, first, last, col)
            if why:
                return "yes", f"{rel} {why}"
            return "no", f"{rel}:{spawned + 1} a closure handed to a spawn opens no transaction around the call"
        why = _own_transaction(lang, src, fn, first, last, col)
        if why:
            return "yes", f"{rel} {why}"
        handed = _handed_to(lang, code, fn, first, col)
        if handed is not None:
            # a callback runs when the code it is handed to calls it, not where it is written
            i, head = handed
            stored = re.search(r"(\w+)\s*(?::|[^=!<>:]=)\s*(?:async\s*)?$", head)
            if stored:
                return "unknown", f"{rel}:{i + 1} a function kept in `{stored.group(1)}` runs where other code calls it"
            target = re.search(r"(\w+)\s*\([^()]*$", head)
            name = target.group(1) if target else ""
            opens = [d for d in _fn_defs(root, lang).get(name) or []
                     if any(OPENS[lang].search(t) for t in files[d[0]][0][d[1] + 1:_block_end(files[d[0]][1], d[1]) + 1])]
            if name and opens and len(opens) == len(_fn_defs(root, lang).get(name) or []):
                return "yes", f"{rel}:{i + 1} handed to `{name}`, which opens a transaction ({opens[0][0]}:{opens[0][1] + 1})"
            return "no", f"{rel}:{i + 1} called from a function handed to `{name or 'other code'}`, which opens no transaction around it"
        if not fn[2]:
            return "no", f"{rel}:{first + 1} module code that opens no transaction around the call"
        if (rel, fn[0]) in seen:
            return "unknown", "the callers call each other"
        seen.add((rel, fn[0]))
        owner = ""
        for i in range(fn[0], -1, -1) if lang == "rust" else ():
            m = re.match(r"^\s*impl(?:<[^>]*>)?\s+(?:[\w:<>, ]+\s+for\s+)?(\w+)", code[i])
            if m and _block_end(code, i) >= fn[1]:
                owner = m.group(1)
                break
        callers, unclear = _callers(lang, files, rel, fn[2], owner)
        if unclear:
            return "unknown", unclear
        live = []
        for f, i, c in callers:
            cfn = _enclosing_fn(lang, files[f][1], i)
            if cfn is None:
                return "unknown", f"the caller at {f}:{i + 1} could not be read"
            if _is_test(lang, f, files[f][1], cfn[0]):
                continue
            live.append((f, i, c, cfn))
        if not live:
            return "no", f"{rel}:{fn[0] + 1} {fn[2]} opens no transaction and nothing that calls it does"
        if depth >= MAX_DEPTH:
            return "unknown", f"the callers of {fn[2]} were not read further than {MAX_DEPTH} calls up"
        outside, unknown = [], []
        for f, i, c, cfn in live[:40]:
            got, why = walk(f, files[f], cfn, i, _stmt_end(files[f][1], i), c, depth + 1)
            if got == "no":
                outside.append(f"{f}:{i + 1}")
            elif got == "unknown":
                unknown.append(why)
        if outside:
            return "no", f"called outside a transaction from {', '.join(outside[:3])}"
        if unknown:
            return "unknown", unknown[0]
        return "yes", f"every caller of {fn[2]} is inside a transaction"

    return walk(rel, src, fn, first, last, None, 0)


SPAWN = re.compile(r"\bspawn(?:_blocking|_local)?\s*\(\s*(?:async\s+)?(?:move\s+)?(?:\|[^|]*\|\s*(?:async\s+)?(?:move\s+)?)?\{")


_DEFS: dict[tuple, dict[str, list[tuple[str, int]]]] = {}


def _fn_defs(root, lang: str) -> dict[str, list[tuple[str, int]]]:
    """Function name -> its definitions outside tests: (file, line index)."""
    files = _files(root, lang)
    key = (str(root), lang)
    if key not in _DEFS:
        out: dict[str, list[tuple[str, int]]] = {}
        for f, (_t, code) in files.items():
            if TEST_FILE[lang].search(f):
                continue
            for i, x in enumerate(code):
                name = _def_name(lang, x)
                if name:
                    out.setdefault(name, []).append((f, i))
        _DEFS[key] = out
    return _DEFS[key]


def _other_work_in_callees(root, lang: str, body: str) -> str:
    """File or network work done by a function the loop calls (`api.fetch_item(id)` -> `self.get(..)` -> `req.send()`),
    followed up to MAX_DEPTH calls down. A name defined in several files counts when the definition in the caller's own
    file does such work (`self.get(..)`), or every definition does (one method on two API clients).
    "" when none is found."""
    files, defs = _files(root, lang), _fn_defs(root, lang)
    calls = re.compile(r"(?<![\w!$])(\w+)\s*(?:::\s*<[^()]*>\s*)?\(")
    memo: dict[tuple[str, int], str] = {}

    def of_def(d: tuple[str, int], depth: int) -> str:
        if d in memo:
            return memo[d]
        memo[d] = ""        # a cycle reaches nothing new
        f, i = d
        text = "\n".join(files[f][1][i + 1:_block_end(files[f][1], i) + 1])     # strings blanked: a name in a message is no call
        hit = OTHER_WORK[lang].search(text)
        got = f"({f}:{i + 1}): {hit.group(0).strip()[:60]}" if hit else ""
        if not got and depth < MAX_DEPTH:
            got = in_text(text, f, depth + 1)
        memo[d] = got
        return got

    def of_name(name: str, at: str, depth: int) -> str:
        found = defs.get(name) or []
        own = [d for d in found if d[0] == at]
        if len(found) > 1 and len(own) == 1:
            found = own
        got = [of_def(d, depth) for d in found]
        return got[0] if got and all(got) else ""

    def in_text(text: str, at: str, depth: int) -> str:
        for name in dict.fromkeys(calls.findall(text)):
            got = of_name(name, at, depth)
            if got:
                return f"{name} -> {got}" if not got.startswith("(") else f"{name} {got}"
        return ""

    return in_text(body, "", 1)


def transaction_per_item(root, member: dict) -> str:
    """Where the write's own function, or one between it and the loop, opens a transaction of its own; "" when none does."""
    rel, line = member.get("file") or "", int(member.get("line") or 0)
    lang = lang_of(rel)
    if not lang or not int(member.get("hop") or 0):
        return ""
    files = _files(root, lang)
    src = files.get(rel)
    if not src or not (1 <= line <= len(src[0])):
        return ""
    fn = _enclosing_fn(lang, src[1], line - 1)
    if fn is not None and fn[2]:
        why = _own_transaction(lang, src, fn, line - 1, _stmt_end(src[1], line - 1))
        if why:
            return f"{rel} {why}"
    folder = rel.rsplit("/", 1)[0]
    for name in [re.split(r"::|\.", str(x))[-1] for x in (member.get("path") or [])[1:-1]]:
        defs = _fn_defs(root, lang).get(name) or []
        if len(defs) > 1:       # one definition in the write's own file, else in its folder (a Go package)
            defs = [d for d in defs if d[0] == rel] or [d for d in defs if d[0].rsplit("/", 1)[0] == folder]
        if len(defs) != 1:
            continue
        f, i = defs[0]
        end = _block_end(files[f][1], i)
        hit = next((j for j in range(i + 1, end + 1) if OPENS[lang].search(files[f][0][j])), None)
        if hit is not None:
            return f"{f} line {hit + 1}: {files[f][0][hit].strip()[:80]}"
    return ""


def _stmt_end(code: list[str], i: int) -> int:
    """The line where the call that starts at line index i closes its parentheses (at most 12 lines on)."""
    p = code[i].find("(")
    return min(_paren_end(code, i, p)[0], i + 12, len(code) - 1) if p >= 0 else i


def durability(root, inventory: dict | None, lang: str = "rust") -> tuple[str, str, str]:
    """(journal mode, synchronous, where from) the application sets on its SQLite connections; SQLite's defaults when none."""
    journal = sync = ""
    for s in (((inventory or {}).get("kinds") or {}).get("transaction") or {}).get("sites") or []:
        if s.get("shape") != "sqlite_open" or s.get("role") == "test" or lang_of(str(s.get("file") or "")) != lang:
            continue
        text = "\n".join((_files(root, lang).get(s["file"]) or ([], []))[0]) if root else ""
        if lang == "go":        # a DSN key of the other driver's dialect is not read by the driver (transaction shapes)
            from .kinds.transaction.shapes import GO_SQLITE_DRIVER, go_ignored_keys
            imported = [n for n, rx in GO_SQLITE_DRIVER.items() if rx.search(text)]
            for key in go_ignored_keys(text, imported[0]) if len(imported) == 1 else []:
                text = text.replace(key, " " * len(key))
        j = re.search(r"journal_mode\W+(?:\w+::)*(\w+)", text, re.I)      # "WAL", `SqliteJournalMode::Wal`
        y = re.search(r"synchronous\W+(?:\w+::)*(\w+)", text, re.I)
        journal = journal or (j.group(1).upper() if j else "")
        sync = sync or (y.group(1).upper() if y else "")
    known_j = journal in ("WAL", "DELETE", "TRUNCATE", "PERSIST", "MEMORY", "OFF")
    known_s = sync in ("OFF", "NORMAL", "FULL", "EXTRA", "0", "1", "2", "3")
    return (journal if known_j else "DELETE", sync if known_s else "FULL",
            "the repository's pragmas" if known_j or known_s else "SQLite's defaults (the code sets none)")


# ---------------------------------------------------------------------------- planning (loopwrites.prepare calls this)

def prepare(plan: dict, p: dict, m: dict, cand: dict, site: dict | None, root, inventory: dict | None) -> dict | None:
    """The member's plan on SQLite; None when the loop is not in a language read here (the caller keeps its own skip)."""
    loop = (p.get("loops") or [{}])[0]
    lang = lang_of(str(loop.get("file") or ""))
    if not lang or loop.get("kind") != "per-item":
        return None         # a loop that polls or pages is not N items of one piece of work
    plan["commit_loop"] = True
    scope, why = transaction_scope(root, loop)
    if scope == "no":
        own = transaction_per_item(root, m)
        if own:
            plan["transaction"] = {"in_one": "per item", "evidence": own[:300]}
            plan["skip"] = "write_loop_transaction_per_item"
            return plan
    plan["transaction"] = {"in_one": scope, "evidence": why[:300]}
    if scope == "yes":
        plan["skip"] = "write_loop_one_transaction"
        return plan
    if scope == "unknown":
        plan["skip"] = "write_loop_transaction_not_known"
        return plan
    journal, sync, basis = durability(root, inventory, lang)
    plan["durability"] = {"journal_mode": journal, "synchronous": sync, "basis": basis}
    from .loopwrites import _loop_text
    body = "\n".join(_strip(_loop_text(root, loop).splitlines()[1:], lang)[1])
    other = OTHER_WORK[lang].search(body) or (AWAITS.search(body) if lang == "node" else None)
    if other:
        plan["other_work"] = other.group(0).strip()[:60]
    else:
        found = _other_work_in_callees(root, lang, body)
        if found:
            plan["other_work"] = found[:120]
    plan["variants"] = [{"rule": "one_transaction", "source": "mechanical",
                         "sql": "BEGIN; /* the loop's writes, unchanged */ COMMIT;"}]
    return plan


# ---------------------------------------------------------------------------- running (loopwrites.run_plan calls this)

def _scratch(sb, tables: list[str], path: str) -> str:
    """A file with the sandbox's schema and the rows of `tables`. "" or why it could not be built."""
    from .engines.sqlite import FUNCTIONS
    if os.path.exists(path):
        os.remove(path)
    con = sqlite3.connect(path, isolation_level=None)
    try:
        for fname, (n, fn) in FUNCTIONS.items():
            con.create_function(fname, n, fn, deterministic=True)
        con.execute("PRAGMA synchronous = OFF")
        con.execute("ATTACH DATABASE ? AS src", (sb.path,))
        objects = con.execute("SELECT type, name, sql FROM src.sqlite_master WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite_%' "
                              "ORDER BY CASE type WHEN 'table' THEN 0 WHEN 'index' THEN 1 WHEN 'view' THEN 2 ELSE 3 END").fetchall()
        made = set()
        late = []
        for typ, name, sql in objects:
            if typ == "trigger":
                late.append(sql)
                continue
            try:
                con.execute(sql)
                made.add(name.lower())
            except sqlite3.Error:
                continue
        for t in tables:
            if t.lower() not in made:
                return f"table {t} is not in the sandbox"
            # a window of the table that holds the rows the statements' values are taken from (writebench: from a third in)
            con.execute(f'INSERT INTO main."{t}" SELECT * FROM src."{t}" LIMIT {SCRATCH_ROWS} OFFSET (SELECT count(*) / 3 FROM src."{t}")')
        for sql in late:
            try:
                con.execute(sql)
            except sqlite3.Error:
                continue
        con.execute("DETACH DATABASE src")
    except sqlite3.Error as e:
        return str(e)[:200]
    finally:
        con.close()
    return ""


def _open(path: str):
    import ctypes
    from .engines import sqlite as S
    m = S.Meter.__new__(S.Meter)
    m.lib, m.version = S._library()
    m.db = ctypes.c_void_p()
    if m.lib.sqlite3_open_v2(path.encode(), ctypes.byref(m.db), 2, None) != 0:      # SQLITE_OPEN_READWRITE
        raise RuntimeError("the scratch file could not be opened")
    m._timer = None
    return m


def _run_side(base: str, work: str, statements: list[str], one_transaction: bool, journal: str, sync: str, tables: list[str],
              timeout_s: float) -> dict:
    from .engines.base import QueryError
    for ext in ("", "-wal", "-shm", "-journal"):
        if os.path.exists(work + ext):
            os.remove(work + ext)
    shutil.copyfile(base, work)
    m = _open(work)
    errors = 0
    try:
        m.run(f"PRAGMA journal_mode = {journal}", timeout_s)
        m.run(f"PRAGMA synchronous = {sync}", timeout_s)
        m._db_status(DB_CACHE_WRITE)                 # reset
        started = time.perf_counter()
        if one_transaction:
            m.run("BEGIN", timeout_s)
        for s in statements:
            try:
                m.run(s, timeout_s)
            except QueryError:
                errors += 1
        if one_transaction:
            m.run("COMMIT", timeout_s)
        ms = (time.perf_counter() - started) * 1000
        pages = m._db_status(DB_CACHE_WRITE)
    finally:
        m.close()
    con = sqlite3.connect(work)
    try:
        h = hashlib.sha1()
        for t in sorted(tables):
            # a column a clock or random default fills is left out: it differs between any two runs
            cols = [f'"{c[1]}"' for c in con.execute(f'PRAGMA table_info("{t}")') if not VOLATILE.search(str(c[4] or ""))]
            rows = sorted(repr(r) for r in con.execute(f'SELECT {", ".join(cols) or "*"} FROM "{t}"'))
            h.update(f"{t}:{len(rows)}\n".encode())
            for r in rows:
                h.update(r.encode())
        state = h.hexdigest()[:16]
    finally:
        con.close()
    return {"time_ms": round(ms, 3), "pages_written": int(pages), "commits": 1 if one_transaction else len(statements) - errors,
            "errors": errors, "state": state}


def run_plan(sb, plan: dict, cfg_loops: dict, log=lambda msg: None, tables=None) -> dict:
    from .writebench import SqliteWrites, choose_values, render, sqlite_literal
    from . import writes as W
    from .loopwrites import settings_of, bare, costs_more
    started = time.monotonic()
    cfg = settings_of(cfg_loops)
    out = {"id": plan["id"], "pattern": plan["pattern"], "fingerprint": plan["fingerprint"], "site_id": plan["site_id"],
           "write_loop": True, "commit_loop": True, "runs": {}, "variants": []}
    if plan.get("skip"):
        out["skip"] = plan["skip"]
        return out
    cand = plan["cand"]
    bad = [t for t in tables or [] if not t.get("ok") and t["name"] in (cand.get("tables") or [])]
    if bad:
        out["skip"], out["tables_not_built"] = "sandbox_table_not_loaded", [t["name"] for t in bad]
        return out
    w = SqliteWrites(sb, cand, W.settings_of((cand.get("write") or {}).get("settings")), log)
    try:
        w.baseline(1)
    except Exception as e:      # noqa: BLE001 - the statement does not run in the sandbox
        out["skip"], out["error"] = "sandbox_could_not_run", str(e)[:200]
        return out
    wd = cand["write"]
    target = bare(wd.get("target") or "")
    written = sorted({target} | {bare(t) for t in wd.get("writes") or []} - {""})
    used = sorted(set(written) | {bare(t) for t in cand.get("tables") or []} - {""})
    base, work = os.path.join(sb.dir, "commit-base.db"), os.path.join(sb.dir, "commit-work.db")
    why = _scratch(sb, used, base)
    if why:
        out["skip"], out["error"] = "sandbox_could_not_run", why
        return out
    rows = w.rows_of(target)
    d = plan.get("durability") or {}
    journal, sync = d.get("journal_mode") or "DELETE", d.get("synchronous") or "FULL"
    timeout_s = float(getattr(sb, "statement_timeout_s", 60))
    rec = {"index": 0, "rule": "one_transaction", "source": "mechanical"}
    said = {}
    try:
        for which, n in (("small", cfg["write_items_small"]), ("typical", cfg["write_items_typical"]), ("heavy", cfg["write_items_heavy"])):
            per = []
            for i in range(n):
                rot = rows[i % len(rows):] + rows[:i % len(rows)] if rows else []
                vals, _ = choose_values(cand, w.types, lambda t, _r=rot: _r if bare(t) == target else w.rows_of(t),
                                        {p: 1000 * (i + 1) for p in w.types}, "", w.cfg, rot or None, 0)
                per.append(sb.frozen(render(w.sql, vals, w.types, sqlite_literal)))
            before = after = None
            for _ in range(max(cfg["write_runs"], 1)):
                b = _run_side(base, work, per, False, journal, sync, written, timeout_s)
                a = _run_side(base, work, per, True, journal, sync, written, timeout_s)
                before = b if before is None or b["time_ms"] < before["time_ms"] else before
                after = a if after is None or a["time_ms"] < after["time_ms"] else after
            if before["errors"] * 2 > n:
                out["skip"] = "write_loop_values_not_chosen"
                return out
            same = before["state"] == after["state"] and before["errors"] == after["errors"]
            rec[which] = {"items": n, "statements_before": n, "statements_after": n, "before": before, "after": after, "same_final_state": same}
            out["runs"][which] = {"items": n, "statements": n, "baseline": before}
            said[which] = (same, before, after)
            log(f"loop {plan['id']} ({plan.get('symbol') or plan['site_id']}) one transaction N={n}: same rows {same}; commits "
                f"{before['commits']} -> 1, pages written {before['pages_written']:,} -> {after['pages_written']:,}, "
                f"{before['time_ms']:.2f} -> {after['time_ms']:.2f} ms ({journal}, synchronous {sync})")
    finally:
        for f in (base, work, work + "-wal", work + "-shm", work + "-journal"):
            if os.path.exists(f):
                os.remove(f)
    if any(not s[0] for s in said.values()):
        rec["verdict"] = "not_shown"
    elif all(said[k][2]["pages_written"] * MIN_PAGES_RATIO <= said[k][1]["pages_written"] and said[k][2]["pages_written"] < said[k][1]["pages_written"]
             and not costs_more(said[k][1]["time_ms"], said[k][2]["time_ms"], 0, 0, float(cfg["write_noise_floor_us"]) / 1000)
             for k in ("typical", "heavy")):
        rec["verdict"] = "fewer_commits_same_rows"
    else:
        rec["verdict"] = "no_gain"
    out["variants"].append(rec)
    out["seconds"] = round(time.monotonic() - started, 1)
    return out


def member_outcome(plan: dict, result: dict | None) -> dict:
    from .loopbench import NEXT_STEP as LN
    tx = plan.get("transaction") or {}

    def done(state, reason, **evidence):
        ev = {**({"transaction": tx} if tx else {}), **evidence}
        return {"state": state, "reason": reason, "next_step": NEXT_STEP.get(reason) or LN.get(reason, "none"), **({"evidence": ev} if ev else {})}
    if plan.get("skip") == "write_loop_one_transaction":
        return done("nothing_to_gain", plan["skip"])
    if plan.get("skip"):
        return done("not_judged", plan["skip"])
    if result is None:
        return done("not_judged", "bench_not_run")
    if result.get("skip"):
        return done("not_judged", result["skip"], **({"error": result["error"]} if result.get("error") else {}))
    rec = (result.get("variants") or [None])[0]
    if rec is None:
        return done("not_judged", "bench_not_run")
    numbers = {k: {"items": rec[k]["items"], "statements_before": rec[k]["statements_before"], "statements_after": rec[k]["statements_after"],
                   "same_final_state": rec[k]["same_final_state"], "commits_before": rec[k]["before"]["commits"], "commits_after": 1,
                   "pages_written_before": rec[k]["before"]["pages_written"], "pages_written_after": rec[k]["after"]["pages_written"],
                   "time_ms_before": rec[k]["before"]["time_ms"], "time_ms_after": rec[k]["after"]["time_ms"]}
               for k in ("small", "typical", "heavy") if rec.get(k)}
    extra = {"runs": numbers, "durability": plan.get("durability") or {},
             "assumes": ["an item that fails with an early return now rolls back the items written before it",
                         "time is this machine's disk; pages written are exact"]}
    if rec.get("verdict") == "not_shown":
        return done("not_judged", "sameness_not_shown", **extra)
    if rec.get("verdict") == "no_gain":
        return done("nothing_to_gain", "write_commit_no_gain", **extra)
    if plan.get("other_work"):
        return done("blocked", "write_commit_holds_lock", tradeoff=True, other_work=plan["other_work"], **extra)
    return done("fixed", "write_commit_verified", **extra)


def register() -> None:
    from . import loopbench as L
    for state, rs in REASONS.items():
        L.REASONS[state] = tuple(dict.fromkeys(tuple(L.REASONS.get(state, ())) + rs))
    L.NEXT_STEP.update(NEXT_STEP)
    L.WORDS.update(WORDS)
    if "write_commit_holds_lock" not in L.ORDER:
        L.ORDER = ("write_commit_holds_lock",) + tuple(L.ORDER)
    for r in ("write_loop_transaction_not_known", "write_loop_transaction_per_item"):
        if r not in L.ORDER:
            L.ORDER = tuple(L.ORDER[:-1]) + (r, L.ORDER[-1])
    for r in ("write_loop_one_transaction", "write_commit_no_gain", "write_commit_verified"):
        if r not in L.ORDER:
            L.ORDER = tuple(L.ORDER) + (r,)
