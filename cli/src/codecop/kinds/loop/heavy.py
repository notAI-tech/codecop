"""A heavy library's entry call on the event loop, measured in the exec container (docs/kinds.md "the loop kind"): an
image opened in `async def` with no thread, reached directly or through sync helpers of the repository (blocking.py
`cpu`).

The replay is CodeCop's own program (no line of the repository runs): the library at the repository's pin, on a generated
input of the size the code allows, through the loop kind's heartbeat (exec_harness `loop_helper`, on the loop, in a thread,
in a process pool). Only the entry call is replayed, never the repository's later resizes, encodes or hashes, so the
stall is a lower bound of the code's, and the finding says so. What the replay does follows what the code does with the
opened image (`use_of`):

  - the image is used (returned, passed on, a pixel method called): the decode (`Image.open(...)` then `load()`); when the
    code calls `draft(mode, box)` first, the same draft, with the box the code states, else the largest reduction the
    library allows (box 1x1: a lower bound whatever box the code asks for);
  - only the header is read (the result discarded, or only `size` / `format` / `mode` / `verify()`): `Image.open` alone.

Size, strongest first (expected.Resolver, key `image_pixels`): a note; a pixel cap the code states and the opening file
uses (a constant or settings field named for a pixel or megapixel limit); else 12 MP, sized by assumption.

The rider (`decoded_twice`): the async function's caller hands the same variable to another function that reaches the same
opener first: one evidence line, no finding of its own.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

from ... import expected
from ...discover.base import is_test_path, read_text

# the heavy entry calls the exec container replays: call -> {lib (import), key (expected.py)}
RUNNABLE = {"PIL.Image.open": {"lib": "PIL", "key": "image_pixels"}}
# attributes and methods of an opened image that read only its header (no pixel is decoded)
HEADER = {"size", "width", "height", "format", "mode", "info", "format_description", "verify", "close", "n_frames",
          "is_animated", "get_format_mimetype", "getexif", "filename"}
PIXEL_CAP = re.compile(r"(?i)^(?=.*(?:max|limit|cap|ceiling))(?=.*(?:pixel|megapixel|_mp$))[A-Za-z0-9_]+$")


_FILES: dict = {}


def py_files(root, given: list[str] | None) -> list[str]:
    """The repository's Python files: the ones handed in, else the repository's listing (the rule and verify stages carry
    no language map)."""
    if given:
        return list(given)
    k = str(root)
    if k not in _FILES:
        from ...discover import list_files
        _FILES[k] = [f for f in list_files(Path(root)) if f.endswith(".py")]
    return _FILES[k]


def runnable(s: dict) -> bool:
    """A `cpu` site of the loop kind whose entry call the exec container replays, with no other call of the same cause in
    the file (`also`: those may reach the library through another helper that does other work; they stay a flag)."""
    sk = s.get("sink") or {}
    return s.get("family") == "cpu" and sk.get("name") in RUNNABLE and not s.get("also") and bool(sk.get("file"))


def _tree(root: Path, rel: str):
    src = read_text(Path(root) / rel)
    try:
        return ast.parse(src or "")
    except (SyntaxError, ValueError, RecursionError):
        return None


def _parents(tree) -> dict:
    out = {}
    for n in ast.walk(tree):
        for ch in ast.iter_child_nodes(n):
            out[ch] = n
    return out


def _func_of(tree, line: int):
    best = None
    for n in ast.walk(tree):
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.lineno <= line <= (n.end_lineno or n.lineno):
            if best is None or n.lineno >= best.lineno:
                best = n
    return best


def _int_pair(node, consts: dict):
    def one(x):
        if isinstance(x, ast.Name) and x.id in consts:
            return consts[x.id][0]
        return expected.evaluate(x)
    if isinstance(node, ast.Name) and node.id in consts:
        return None
    if isinstance(node, (ast.Tuple, ast.List)) and len(node.elts) == 2:
        a, b = one(node.elts[0]), one(node.elts[1])
        if a and b and a > 0 and b > 0:
            return [int(a), int(b)]
    return None


def use_of(root: Path, rel: str, line: int) -> dict:
    """What the code does with the image `Image.open` returns at rel:line: {decode: bool, draft: bool, box: [w, h] or None,
    mode: the draft's mode or None}. Unknown use counts as a decode."""
    out = {"decode": True, "draft": False, "box": None, "mode": None}
    tree = _tree(root, rel)
    if tree is None:
        return out
    par = _parents(tree)
    call = next((n for n in ast.walk(tree) if isinstance(n, ast.Call) and n.lineno == line
                 and ast.unparse(n.func).split(".")[-1] == "open"), None)
    fn = _func_of(tree, line)
    if call is None or fn is None:
        return out
    up = par.get(call)
    var = None
    if isinstance(up, ast.Expr):
        return {**out, "decode": False}
    if isinstance(up, ast.Assign) and len(up.targets) == 1 and isinstance(up.targets[0], ast.Name):
        var = up.targets[0].id
    elif isinstance(up, ast.withitem) and isinstance(up.optional_vars, ast.Name):
        var = up.optional_vars.id
    elif isinstance(up, ast.Attribute):
        return {**out, "decode": up.attr not in HEADER}
    if var is None:
        return out
    consts = expected.module_constants(tree)
    decode = False
    for n in ast.walk(fn):
        if not (isinstance(n, ast.Name) and n.id == var and isinstance(n.ctx, ast.Load)):
            continue
        p = par.get(n)
        if isinstance(p, ast.Attribute) and p.value is n:
            if p.attr == "draft" and isinstance(par.get(p), ast.Call):
                c = par[p]
                args = list(c.args) + [k.value for k in c.keywords]
                out["draft"] = True
                out["box"] = _int_pair(args[1], consts) if len(args) > 1 else None
                m = args[0] if args else None
                out["mode"] = m.value if isinstance(m, ast.Constant) and isinstance(m.value, str) else None
                continue
            if p.attr in HEADER:
                continue
        decode = True
    return {**out, "decode": decode}


def _field_value(node):
    """A number from a literal, or from a settings field `Field(default=50.0)` / `Field(50.0)`."""
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
        return float(node.value)
    v = expected.evaluate(node) if node is not None else None
    if v is not None:
        return float(v)
    if isinstance(node, ast.Call) and ast.unparse(node.func).split(".")[-1] == "Field":
        d = next((k.value for k in node.keywords if k.arg == "default"), node.args[0] if node.args else None)
        if isinstance(d, ast.Constant) and isinstance(d.value, (int, float)) and not isinstance(d.value, bool):
            return float(d.value)
        if d is not None:
            v = expected.evaluate(d)
            return float(v) if v is not None else None
    return None


def pixel_caps(root: Path, files: list[str], opener: str) -> list[dict]:
    """Pixel limits the code states and the opening file uses: [{key: image_pixels, value, ref, name}] (a module constant
    or a class field, named for a pixel or megapixel limit; megapixels when the name says so)."""
    used_tree = _tree(root, opener)
    if used_tree is None:
        return []
    used = {n.id for n in ast.walk(used_tree) if isinstance(n, ast.Name)} | {n.attr for n in ast.walk(used_tree) if isinstance(n, ast.Attribute)}
    out = []
    for rel in files:
        if is_test_path(rel) or not rel.endswith(".py"):
            continue
        src = read_text(Path(root) / rel) or ""
        if not re.search(r"(?i)pixel|_mp\b", src):
            continue
        tree = _tree(root, rel)
        if tree is None:
            continue
        for st in ast.walk(tree):
            if not isinstance(st, (ast.Assign, ast.AnnAssign)) or st.value is None:
                continue
            tgts = st.targets if isinstance(st, ast.Assign) else [st.target]
            for t in tgts:
                name = t.id if isinstance(t, ast.Name) else t.attr if isinstance(t, ast.Attribute) else ""
                if not name or not PIXEL_CAP.match(name) or name not in used:
                    continue
                v = _field_value(st.value)
                if not v or v <= 0:
                    continue
                px = int(v * 1_000_000) if re.search(r"(?i)megapixel|_mp$", name) else int(v)
                out.append({"key": "image_pixels", "value": px, "ref": f"{rel}:{st.lineno}", "name": name})
    return out[:4]


SNIPPET = '''"""CodeCop's replay of {call} (its own program: no line of the repository runs). {how}"""
import hashlib
import io
import random

from PIL import Image

MODE = {mode!r}
BOX = {box!r}


def codecop_input(size, seed):
    """A photo-like JPEG of `size` pixels (3:2: smooth gradients with sensor-like noise), the same bytes for one seed."""
    w = max(16, int((size * 1.5) ** 0.5))
    h = max(16, size // w)
    random.seed(seed)
    grad = Image.linear_gradient("L").resize((w, h))
    radial = Image.radial_gradient("L").resize((w, h))
    noise = Image.effect_noise((w, h), 16)
    img = Image.merge("RGB", (Image.blend(grad, noise, 0.15), Image.blend(radial, noise, 0.15),
                              Image.blend(grad.transpose(Image.Transpose.FLIP_LEFT_RIGHT), radial, 0.5)))
    out = io.BytesIO()
    img.save(out, format="JPEG", quality=90)
    return out.getvalue()


class Done:
    """What the same-output check reads: the hash of the decoded pixels, the size and the mode."""

    def __init__(self, v):
        self._v = v

    def tolist(self):
        return self._v


class Decoded:
    """The decoded image; its pixels are hashed after the timing (exec_harness equal.record calls tolist), in a process
    pool worker before it is sent back."""

    def __init__(self, im):
        self._im = im

    def tolist(self):
        return [hashlib.sha256(self._im.tobytes()).hexdigest(), list(self._im.size), self._im.mode]

    def __reduce__(self):
        return (Done, (self.tolist(),))


def codecop_decode(x):
    im = Image.open(io.BytesIO(x))
    if BOX:
        im.draft(MODE, tuple(BOX))
    im.load()
    return Decoded(im)


def codecop_header(x):
    im = Image.open(io.BytesIO(x))
    return [list(im.size), im.mode, im.format]
'''


def snippet(call: str, use: dict) -> tuple[str, list[str], str]:
    """(program text, imports, the function to call) for a runnable entry call and what the code does with its result."""
    if not use.get("decode"):
        how = "Only the header is read, as the code does."
        return SNIPPET.format(call=call, how=how, mode=None, box=None), ["PIL"], "codecop_header"
    box = use.get("box") or ([1, 1] if use.get("draft") else None)
    how = ("Decoded, with the code's draft box." if use.get("box") else
           "Decoded at the largest reduction draft() allows (the code's box is not read): a lower bound." if use.get("draft") else
           "Decoded in full, as the code does.")
    return SNIPPET.format(call=call, how=how, mode=use.get("mode"), box=box), ["PIL"], "codecop_decode"


def replay_words(use: dict) -> str:
    """How the entry call was replayed, for the finding's inputs."""
    if not use.get("decode"):
        return "Image.open only (the code reads the header, no pixel is decoded)"
    if use.get("box"):
        return f"decoded with the code's draft box {use['box'][0]}x{use['box'][1]}; the code's later work is not replayed: a lower bound"
    if use.get("draft"):
        return ("decoded at the largest reduction draft() allows (the code's draft box is not read); the code's later work is "
                "not replayed: a lower bound")
    return "decoded in full; the code's later work (resizes, encodes, hashes) is not replayed: a lower bound"


# --- the rider: the same opener reached twice with the same variable on one path ---------------------------------------------

def _callee(n: ast.Call) -> str:
    f = n.func
    return f.attr if isinstance(f, ast.Attribute) else f.id if isinstance(f, ast.Name) else ""


def _names(n: ast.Call) -> set[str]:
    return {a.id for a in list(n.args) + [k.value for k in n.keywords] if isinstance(a, ast.Name)}


def decoded_twice(root: Path, files: list[str], c: dict, cap: int = 3) -> str:
    """'decoded twice on this path: a.py:225 compute_phash(content) then :241 process_and_store(content)' when an async
    caller of the site's function hands the same variable first to another function that reaches the same opener (calls
    it in its own body); '' when none. Handler plus one call down, as the code is written."""
    t = c.get("through") or {}
    fn, opener = str(c.get("function") or ""), str(t.get("name") or "").split(".")[-1]
    tree = _tree(root, str(t.get("file") or c.get("file") or "")) if opener else None
    if not fn or tree is None:
        return ""
    reach = {d.name for d in ast.walk(tree) if isinstance(d, (ast.FunctionDef, ast.AsyncFunctionDef)) and d.name not in (fn, opener)
             and any(isinstance(n, ast.Call) and _callee(n) == opener for n in ast.walk(d))}
    if not reach:
        return ""
    hits = []
    for rel in files:
        if is_test_path(rel) or not rel.endswith(".py"):
            continue
        src = read_text(Path(root) / rel) or ""
        if fn not in src or not any(r in src for r in reach):
            continue
        mt = _tree(root, rel)
        for h in (d for d in ast.walk(mt or ast.Module(body=[])) if isinstance(d, ast.AsyncFunctionDef)):
            calls = sorted((n for n in ast.walk(h) if isinstance(n, ast.Call)), key=lambda n: n.lineno)
            for second in (n for n in calls if _callee(n) == fn):
                for first in (n for n in calls if n.lineno < second.lineno and _callee(n) in reach):
                    shared = sorted(_names(first) & _names(second))
                    if shared:
                        hits.append(f"{rel}:{first.lineno} {_callee(first)}({shared[0]}) then :{second.lineno} {fn}({shared[0]})")
                        break
    if not hits:
        return ""
    return "decoded twice on this path: " + "; ".join(hits[:cap]) + (f"; and {len(hits) - cap} more" if len(hits) > cap else "")


__all__ = ["RUNNABLE", "runnable", "use_of", "pixel_caps", "snippet", "replay_words", "decoded_twice"]
