"""The inventory of interactive UI elements (docs/internal/frontend-part.md, stage 1): deterministic, no agent, nothing of
the repository runs. Files are read from the working tree or from a commit (`git show`), never executed.

Two modes over one parser:
  full     every interactive element of every UI file (the denominator of a full frontend scan)
  changed  the elements on the changed lines of a diff, plus the places that use a component whose definition changed

Interactive means: a native control (button, input, select, textarea, form, dialog, summary), an interactive ARIA role, an
event-handler or two-way-binding prop, a name imported from a known component library that matches an interactive name
(Button, Trigger, Item in a menu...), or a local component that, one level deep, renders such an element.
A leaf (a button) is listed when any line inside it changed; a container (dialog, menu, form) only when its opening tag
changed or it is wholly new: the controls inside it are listed on their own.

Grouping (one control, one record): the parts of one menu or dialog (its trigger, content and portal) under the root or
trigger that is listed; a control wrapped by a trigger that delegates to its child (`asChild`); the inside of a local
component whose usages are listed (the usages are the controls a person sees).

Element id: `route › component › <Tag> "label"` (no line number): route from the file path (Next app/ and pages/,
SvelteKit routes/, Nuxt pages/) or a react-router table (`path` next to `element`/`Component`), the enclosing component,
the tag, and the label a person reads (aria-label, title, placeholder, an i18n key, or the text).
"""

from __future__ import annotations

import os
import re
import subprocess
from collections import Counter, defaultdict
from pathlib import Path

from .. import site_id
from .markup import El, declared_names, parse_sfc, parse_tsx, sfc_scripts, tsx_components

UI_EXT = (".tsx", ".jsx", ".vue", ".svelte")
JS_EXT = (".js", ".mjs")
EXCLUDE_FILE = re.compile(r"(\.test\.|\.spec\.|\.stories\.|\.story\.|\.browser\.|__tests__/|__mocks__/|(^|/)e2e/|(^|/)cypress/|"
                          r"(^|/)playwright/|\.d\.ts$|\.min\.js$)")
SKIP_DIR = re.compile(r"(^|/)(node_modules|dist|build|out|\.next|\.nuxt|\.svelte-kit|\.output|coverage|vendor|public|static|"
                      r"storybook-static|\.git)(/|$)")
GENERATED = re.compile(r"(^|/)(generated|__generated__|gen)(/|$)|\.gen\.|\.generated\.")
JSX_IN_JS = re.compile(r"(return\s*\(?\s*<[A-Za-z>]|=>\s*\(?\s*<[A-Za-z>]|React\.createElement)")
SETTINGS = {"max_files": 20000, "max_file_bytes": 400_000, "minified_avg_line": 400, "follow_identifiers": True, "max_refs": 10}

KNOWN_LIBS = re.compile(
    r"^(@radix-ui/|radix-ui$|@base-ui|@headlessui/|@mui/|@chakra-ui/|bits-ui$|reka-ui$|radix-vue$|"
    r"shadcn-vue|@ark-ui/|react-aria-components$|react-aria$|@mantine/|antd$|element-plus$|naive-ui$|"
    r"vuetify|primevue|@nextui-org/|@heroui/|@ariakit/|cmdk$|vaul$|react-day-picker$|@kobalte/|"
    r"melt-ui|@melt-ui/|@skeletonlabs/|flowbite|@tanstack/react-select|react-select$|sonner$|"
    r"react-bootstrap$|@fluentui/|@blueprintjs/|semantic-ui-react$|quasar$|@ionic/|@nuxt/ui$|@tamagui/|react-native$)")
NATIVE_LEAF = {"button", "input", "textarea", "select", "option", "summary", "details"}
NATIVE_CONTAINER = {"form", "dialog"}
LEAF_ROLES = {"button", "link", "checkbox", "radio", "switch", "tab", "menuitem", "menuitemcheckbox", "menuitemradio", "option",
              "combobox", "slider", "textbox", "searchbox", "spinbutton", "treeitem", "gridcell"}
CONTAINER_ROLES = {"dialog", "alertdialog", "menu", "menubar", "listbox", "tablist", "toolbar", "radiogroup", "tree", "grid"}
HANDLER = re.compile(
    r"^(on(Click|Change|Input|Submit|KeyDown|KeyUp|KeyPress|PointerDown|PointerUp|MouseDown|MouseUp|"
    r"DoubleClick|DblClick|ContextMenu|Select|CheckedChange|ValueChange|OpenChange|Toggle|Drop|DragStart|"
    r"Pressed|PressedChange|Press)"
    r"|on(click|change|input|submit|keydown|keyup|keypress|pointerdown|pointerup|mousedown|mouseup|"
    r"dblclick|contextmenu|select|toggle|drop|dragstart)"
    r"|on:(click|change|input|submit|keydown|keyup|pointerdown|mousedown|dblclick|contextmenu|select|toggle)"
    r"|@(click|change|input|submit|keydown|keyup|pointerdown|mousedown|dblclick|contextmenu|select|"
    r"update:[\w-]+|open-auto-focus)(\.[\w.]+)?"
    r"|v-on:\w+(\.[\w.]+)?|v-model(:[\w-]+)?(\.[\w.]+)?|bind:(value|checked|group|open|files))$")
CONTAINER_HANDLER = re.compile(r"^(onOpenChange|bind:open|@update:open|v-model:open|@open-auto-focus)$")
NAME_EXCLUDE = re.compile(
    r"(Tooltip|Separator|Label|Portal|Provider|Header|Title|Description|Footer|Icon|Overlay|Viewport|"
    r"Arrow|Indicator|Shortcut|Skeleton|Badge|Avatar|Kbd|Spinner|Loader|Image|Text|Heading|Group|"
    r"Placeholder|Value|ScrollArea|Scrollbar|Card)$")
NAME_CONTAINER = re.compile(
    r"(Dialog|AlertDialog|Modal|Drawer|Sheet|Popover|DropdownMenu|ContextMenu|Menubar|Menu|Tabs|Form|"
    r"Command|Accordion|Collapsible|NavigationMenu|HoverCard)(\.?Root|\.?Content|Content)?$|"
    r"\.(Root|Content)$|^(Root|Content)$")
NAME_LEAF = re.compile(
    r"(Button|IconButton|Input|Textarea|TextArea|Select|SelectTrigger|Checkbox|Radio|RadioGroupItem|Switch|"
    r"Toggle|ToggleGroupItem|Slider|Combobox|ComboBox|Autocomplete|DatePicker|DateRangePicker|Calendar|"
    r"TimePicker|ColorPicker|Picker|Trigger|Close|Item|CheckboxItem|RadioItem|SubTrigger|Tab|TabsTrigger|"
    r"Search|SearchInput|Upload|Dropzone|Pagination|Stepper|Rating|NumberInput|PinInput|Chip|Field|"
    r"Editable\w*|Timecode)$")
NAME_NEVER = re.compile(r"(Tooltip|HoverCard|Toast|Toaster|Separator|Skeleton|Icon$|Provider$|Portal$)")
ITEM_CONTEXT = re.compile(r"(Menu|Select|Command|Dropdown|Listbox|Combobox|Radio|Toggle|Accordion|Tabs|Navigation)")
FAMILY_PART = re.compile(r"^(\w+?)\.?(Trigger|Content|Portal)$")
LINK_TAGS = {"a", "Link", "NavLink", "RouterLink", "router-link", "NuxtLink", "nuxt-link"}
IMPORT_RE = re.compile(r"import\s+(?!type\s)([^;]*?)\s+from\s+[\"']([^\"']+)[\"']", re.S)
I18N = re.compile(r"""\b(?:t|\$t|gt|i18n\.t|m|intl\.formatMessage)\s*[(`]\s*(?:msg\()?\s*\{?\s*(?:id:\s*)?["'`]([^"'`]+)["'`]""")


# ---------------------------------------------------------------- sources
class Source:
    """A repository's files: the working tree (sha None) or one commit (read with git, never checked out)."""

    def __init__(self, root: Path | str, sha: str | None = None):
        self.root, self.sha = Path(root), sha
        self.paths = set(self._list())
        self._cache: dict[str, bytes | None] = {}

    def _git(self, *args: str) -> str | None:
        try:
            r = subprocess.run(["git", "-C", str(self.root), "-c", "core.hooksPath=/dev/null", *args], capture_output=True, text=True)
        except OSError:
            return None
        return r.stdout if r.returncode == 0 else None

    def _list(self) -> list[str]:
        out = self._git("ls-tree", "-r", "--name-only", self.sha) if self.sha else self._git("ls-files", "--cached", "--others",
                                                                                               "--exclude-standard")
        if out is not None:
            return [p for p in out.splitlines() if p]
        paths = []
        for d, dirs, files in os.walk(self.root):
            rel = os.path.relpath(d, self.root)
            dirs[:] = [x for x in dirs if not SKIP_DIR.search(f"{'' if rel == '.' else rel + '/'}{x}/")]
            paths += [os.path.normpath(os.path.join(rel, f)) for f in files]
        return paths

    def read(self, path: str) -> bytes | None:
        if path not in self._cache:
            data = None
            if self.sha:
                try:
                    r = subprocess.run(["git", "-C", str(self.root), "show", f"{self.sha}:{path}"], capture_output=True)
                    data = r.stdout if r.returncode == 0 else None
                except OSError:
                    data = None
            else:
                try:
                    data = (self.root / path).read_bytes()
                except OSError:
                    data = None
            self._cache[path] = data
        return self._cache[path]


UNSUPPORTED = (".astro", ".html", ".htm", ".hbs", ".handlebars", ".erb", ".mdx", ".njk", ".twig", ".cshtml", ".razor", ".heex",
               ".jinja", ".jinja2", ".liquid", ".pug", ".ejs", ".marko", ".blade.php")


def skip_reason(path: str) -> str | None:
    """Why a file is not read as UI: None for a UI file; `tests`, `unsupported file type` (markup the parser does not
    read: Astro, HTML templates...), or `not UI`. A generated file is read, and its elements are `not reviewed`."""
    if SKIP_DIR.search(path):
        return "not UI"
    if EXCLUDE_FILE.search(path):
        return "tests"
    if path.endswith(UNSUPPORTED):
        return "unsupported file type"
    return None if path.endswith(UI_EXT + JS_EXT) else "not UI"


def not_reviewed(path: str) -> str:
    """Why the elements of a UI file are listed but not reviewed: generated files (a person does not edit them)."""
    return "generated files" if GENERATED.search(path) else ""


# ---------------------------------------------------------------- imports and resolution
def parse_imports(code: str) -> dict[str, tuple[str, str]]:
    imp: dict[str, tuple[str, str]] = {}
    for spec, src in IMPORT_RE.findall(code):
        spec = spec.strip()
        m = re.match(r"\*\s+as\s+(\w+)", spec)
        if m:
            imp[m.group(1)] = (src, "*")
            continue
        default = re.match(r"^([A-Za-z_$][\w$]*)\s*(,|$)", spec)
        if default:
            imp[default.group(1)] = (src, "default")
        braces = re.search(r"\{([^}]*)\}", spec)
        if braces:
            for part in braces.group(1).split(","):
                part = re.sub(r"^\s*type\s+", "", part).strip()
                if part:
                    a, _, b = part.partition(" as ")
                    imp[(b or a).strip()] = (src, a.strip())
    return imp


class Resolver:
    def __init__(self, source: Source):
        self.s = source
        self.memo: dict = {}

    def pkg_root(self, path: str) -> str:
        d = os.path.dirname(path)
        while d:
            if f"{d}/package.json" in self.s.paths:
                return d
            d = os.path.dirname(d)
        return ""

    def resolve(self, from_file: str, spec: str) -> str | None:
        root = self.pkg_root(from_file)
        pre = f"{root}/" if root else ""
        if spec.startswith("."):
            base = os.path.normpath(os.path.join(os.path.dirname(from_file), spec))
        elif spec.startswith("$lib/"):
            base = f"{pre}src/lib/{spec[5:]}"
        elif spec.startswith(("@/", "~/")):
            base = f"{pre}src/{spec[2:]}"
            if not any(p.startswith(base) for p in (base + ".tsx", base + ".ts", base + "/index.ts") if p in self.s.paths):
                alt = f"{pre}{spec[2:]}"         # Next/Nuxt projects without src/
                if any(c in self.s.paths for c in (alt + e for e in (".tsx", ".ts", ".jsx", ".js", ".vue", "/index.ts", "/index.tsx"))):
                    base = alt
        else:
            return None
        for cand in (base, *[base + e for e in (".tsx", ".ts", ".jsx", ".js", ".vue", ".svelte")],
                     *[f"{base}/index{e}" for e in (".tsx", ".ts", ".js", ".jsx")]):
            if cand in self.s.paths:
                return cand
        return None


# ---------------------------------------------------------------- interactivity
def sfc_name(path: str) -> str:
    """The component a Vue or Svelte file defines: its file name in PascalCase (`editor-panel.vue` -> EditorPanel)."""
    base = os.path.splitext(os.path.basename(path))[0]
    if base.lower() in ("index", "+page", "+layout"):
        base = os.path.basename(os.path.dirname(path)) or base
    return "".join(p[:1].upper() + p[1:] for p in re.split(r"[^0-9A-Za-z]+", base) if p)


def attr_role(el: El) -> str:
    return el.attrs.get("role", "").strip("\"'{} ")


def name_kind(name: str) -> str | None:
    last = name.split(".")[-1]
    if NAME_NEVER.search(name):
        return None
    if NAME_EXCLUDE.search(last) and not re.search(r"(Trigger|Item|Close)$", last):
        return None
    if re.search(r"Item$", last) and not (ITEM_CONTEXT.search(name) or name.count(".")):
        return None
    if re.search(r"Trigger$", last) and re.search(r"Tooltip|HoverCard", name):
        return None
    if NAME_CONTAINER.search(name) and not NAME_LEAF.search(last):
        return "container"
    if NAME_LEAF.search(last) or NAME_LEAF.search(name):
        return "leaf"
    if NAME_CONTAINER.search(name):
        return "container"
    return None


def own_signals(el: El) -> tuple[str, str] | None:
    tag = el.tag
    low = tag.lower() if "-" not in tag and tag[:1].islower() else tag
    if low in NATIVE_LEAF:
        return "leaf", "native"
    if low in NATIVE_CONTAINER:
        return "container", "native"
    role = attr_role(el)
    if role in LEAF_ROLES:
        return "leaf", f"role={role}"
    if role in CONTAINER_ROLES:
        return "container", f"role={role}"
    for k in el.attrs:
        if CONTAINER_HANDLER.match(k):
            return "container", f"handler {k}"
    for k in el.attrs:
        if HANDLER.match(k):
            return "leaf", f"handler {k}"
    return None


def same_file_body(text: str, name: str) -> str | None:
    m = re.search(rf"(?:function\s+{re.escape(name)}\s*[<(]|(?:const|let)\s+{re.escape(name)}\s*[:=])", text)
    if not m:
        return None
    nxt = re.search(r"\n(?:export\s+)?(?:default\s+)?(?:function|const|let|class|interface|type)\s", text[m.end():])
    return text[m.start(): m.end() + (nxt.start() if nxt else len(text))]


def _count_interactive(els: list[El], imports: dict) -> int:
    n = 0
    for el in els:
        if own_signals(el):
            n += 1
            continue
        root = el.tag.split(".")[0]
        if root in imports and KNOWN_LIBS.search(imports[root][0]) and name_kind(el.tag):
            n += 1
        elif el.tag[:1].isupper() and name_kind(el.tag):
            n += 1
    return n


class Classifier:
    """Whether an element is interactive, and why. Memoized per tag within one file; a local component is read once per
    repository (one level deep)."""

    def __init__(self, resolver: Resolver, file: str, text: str, imports: dict, lang: str):
        self.r, self.file, self.text, self.imports, self.lang = resolver, file, text, imports, lang
        self.memo: dict = {}

    def target(self, el: El) -> tuple[str, str] | None:
        """(file, export name) of the local component a tag names; (file, name) of one defined in this file."""
        root = el.tag.split(".")[0]
        if not root[:1].isupper():
            return None
        if root in self.imports:
            src, orig = self.imports[root]
            path = self.r.resolve(self.file, src)
            if path and path.endswith((".vue", ".svelte")):
                return path, sfc_name(path)
            return (path, root if orig in ("*", "default") else orig) if path else None
        if self.lang == "tsx" and same_file_body(self.text, root) is not None:
            return self.file, root
        return None

    def classify(self, el: El) -> tuple[str, str] | None:
        sig = own_signals(el)
        if sig:
            return sig
        name = el.tag
        if name[:1].islower() and "." not in name and "-" not in name:
            return None
        if name not in self.memo:
            self.memo[name] = self._component(name)
        return self.memo[name]

    def _component(self, name: str) -> tuple[str, str] | None:
        root = name.split(".")[0]
        if NAME_NEVER.search(name):
            return None
        nk = name_kind(name)
        if root in self.imports:
            src, orig = self.imports[root]
            if KNOWN_LIBS.search(src):
                return (nk, f"library {src}") if nk else None
            path = self.r.resolve(self.file, src)
            if path:
                if nk:
                    return nk, f"local {path} (name)"
                inner = renders_interactive(self.r, path, orig if orig not in ("*", "default") else root)
                if inner:
                    return ("container" if inner >= 2 else "leaf"), f"local {path} renders {inner} interactive"
                return None
            return (nk, f"name, unresolved import {src}") if nk else None
        if self.lang == "tsx":
            body = same_file_body(self.text, root)
            if body is not None:
                if nk:
                    return nk, "same-file component (name)"
                try:
                    n = _count_interactive(parse_tsx(body.encode()), {})
                except Exception:       # noqa: BLE001
                    n = 0
                if n:
                    return ("container" if n >= 2 else "leaf"), f"same-file component renders {n} interactive"
                return None
        return (nk, "name only (no import found)") if nk else None


def renders_interactive(resolver: Resolver, path: str, export_name: str) -> int:
    key = ("renders", path, export_name)
    if key in resolver.memo:
        return resolver.memo[key]
    resolver.memo[key] = 0
    raw = resolver.s.read(path)
    n = 0
    if raw is not None:
        text = raw.decode("utf8", "replace")
        if path.endswith((".ts", ".js")) and "/index." in path:
            m = re.search(rf"export\s*\{{[^}}]*\b{re.escape(export_name)}\b[^}}]*\}}\s*from\s*[\"']([^\"']+)", text)
            if m:
                p2 = resolver.resolve(path, m.group(1))
                if p2 and p2.endswith(UI_EXT):
                    raw = resolver.s.read(p2)
                    text, path = (raw.decode("utf8", "replace") if raw else ""), p2
        try:
            if path.endswith((".tsx", ".jsx")):
                body = same_file_body(text, export_name) or text
                n = _count_interactive(parse_tsx(body.encode()), {})
                if not n:
                    for local, (src, _) in parse_imports(text).items():
                        if KNOWN_LIBS.search(src) and name_kind(local) and re.search(rf"<{local}\b", body):
                            n += 1
            elif path.endswith((".vue", ".svelte")):
                els, script = parse_sfc(text, "vue" if path.endswith(".vue") else "svelte", "")
                n = _count_interactive(els, parse_imports(script))
        except Exception:       # noqa: BLE001 -- a file the parser cannot read renders nothing it can count
            n = 0
    resolver.memo[key] = n
    return n


# ---------------------------------------------------------------- labels, routes
KEY_CALL = re.compile(r"""\b[\w$.]+\(\s*["'`]([\w$-]+(?:[.:][\w$-]+)+|[a-z][a-z0-9]*(?:_[a-z0-9]+)+)["'`]\s*[,)]""")
SIMPLE_EXPR = re.compile(r"^[\w$.?!\[\]'\"]+$")


def _expr_label(v: str) -> str:
    """An expression's label: an i18n key (`t('a.b')`, `localize('com_x')`), a plain name (`label`, `item.title`), or ""
    for anything longer (markup, conditions): the element id must stay readable and stable."""
    m = I18N.search(v) or KEY_CALL.search(v)
    if m:
        return f"i18n:{m.group(1)}"
    v = v.strip().strip("{}").strip()
    return f"expr:{v}" if v and len(v) <= 40 and SIMPLE_EXPR.match(v) else ""


def label_of(el: El) -> str:
    """The words a person reads on the element: aria-label, title, placeholder, an i18n key, or its text."""
    for k in ("aria-label", ":aria-label", "title", ":title", "placeholder", ":placeholder", "tooltip", "label", ":label", "text", "name"):
        v = el.attrs.get(k)
        if v and v != "true":
            lit = re.match(r"""^\{?\s*["'`]([^"'`{}$<>]+)["'`]\s*\}?$""", v)
            if lit and not k.startswith(":"):
                return lit.group(1).strip()[:60]
            got = _expr_label(v)
            if got or k == "name":
                if got:
                    return got
                continue
    t = re.sub(r"\s+", " ", el.text).strip()
    if t and not t.startswith(("{", "<", "/>")):
        return t[:60]
    if t.startswith("{") and not t.startswith("{#"):
        got = _expr_label(t)
        if got:
            return got
    i = el.src.find(el.open_text)
    if el.open_text.rstrip().endswith("/>") or i < 0:
        return ""
    inner = el.src[i + len(el.open_text):]
    inner = re.sub(r"<[^>]*>", " ", inner)
    inner = re.sub(r"\s+", " ", inner).strip()
    if inner and len(inner) < 60 and not re.search(r"[{}<>=]", inner):
        return inner
    return ""


def _segments(s: str) -> list[str]:
    return [x for x in s.split("/") if x and not (x.startswith("(") and x.endswith(")")) and not x.startswith("@")]


def route_of(path: str) -> str:
    """The URL a file serves by the framework's path conventions, or "" (a component)."""
    m = re.search(r"(?:^|/)app/(.*?)/?(page|layout|route|template|loading|error)\.(tsx|jsx|ts|js)$", path)
    if m:
        return "/" + "/".join(_segments(m.group(1)))
    m = re.search(r"(?:^|/)src/routes/(.*?)/?\+(page|layout)\.svelte$", path)
    if m:
        return "/" + "/".join(_segments(m.group(1)))
    m = re.search(r"(?:^|/)(?:src/)?pages/(.*)\.(tsx|jsx|vue|svelte|js)$", path)
    if m and "/components/" not in path and not re.search(r"(^|/)_(app|document)$", m.group(1)) \
            and not any(x[:1].isupper() for x in m.group(1).split("/")):        # PascalCase: a SPA's page components
        return "/" + re.sub(r"(^|/)index$", "", m.group(1))
    m = re.search(r"(?:^|/)(?:app|src)/routes/(.*)\.(tsx|jsx)$", path)       # remix, react-router, TanStack file routes
    if m:
        segs = [s for s in re.split(r"[./]", m.group(1)) if s and s not in ("_index", "index", "route", "lazy")
                and not s.startswith("_") and not s.startswith("-")]
        return "/" + "/".join(s.replace("$", ":") for s in segs)
    return ""


ROUTER_PAIR = re.compile(r"""path\s*[:=]\s*\{?\s*["'`]([^"'`]*)["'`]\s*\}?[^<>{}]{0,200}?(?:element\s*[:=]\s*\{?\s*<\s*([A-Z]\w*)|"""
                         r"""Component\s*[:=]\s*\{?\s*([A-Z]\w*)|component\s*[:=]\s*\{?\s*([A-Z]\w*))""", re.S)


ROUTER_FILE = re.compile(r"(?i)(rout[a-z]*\.(t|j)sx?$|/rout[a-z]*/[^/]+\.(t|j)sx?$|(^|/)(app|main|index)\.(t|j)sx?$)")


def router_routes(source: Source, files: list[str]) -> dict[str, str]:
    """{component name: path} from react-router style tables (`path` beside `element`/`Component`) and vue-router
    (`path` beside `component`), where cheap: only files that mention a router."""
    out: dict[str, str] = {}
    for f in files:
        if not ROUTER_FILE.search(f):
            continue
        raw = source.read(f)
        if not raw or b"path" not in raw or not re.search(rb"Route|createBrowserRouter|createRouter|routes", raw):
            continue
        for m in ROUTER_PAIR.finditer(raw.decode("utf8", "replace")):
            comp = m.group(2) or m.group(3) or m.group(4)
            if comp and comp not in out:
                out[comp] = "/" + m.group(1).lstrip("/")
    return out


def import_routes(source: Source, resolver: Resolver, files: list[str]) -> dict[str, str]:
    """{component file: route} for the files a route file imports directly: the route when one route imports it,
    `(shared)` when several do. One level: deeper components keep no route."""
    seen: dict[str, set] = {}
    for f in files:
        r = route_of(f)
        if not r:
            continue
        raw = source.read(f)
        if not raw:
            continue
        for src, _ in parse_imports(raw.decode("utf8", "replace")).values():
            p = resolver.resolve(f, src)
            if p and p != f and not route_of(p):
                seen.setdefault(p, set()).add(r)
    return {p: (next(iter(rs)) if len(rs) == 1 else "(shared)") for p, rs in seen.items()}


def element_id(rec: dict) -> str:
    lab = f' "{rec["label"]}"' if rec.get("label") else ""
    return f'{rec.get("route") or "-"} › {rec.get("component") or "-"} › <{rec["tag"]}>{lab}'


# ---------------------------------------------------------------- parsing one file
class FileModel:
    def __init__(self, path: str, els: list[El], imports: dict, lang: str, text: str, cls: Classifier):
        self.path, self.els, self.imports, self.lang, self.text, self.cls = path, els, imports, lang, text, cls


def load_file(source: Source, resolver: Resolver, path: str) -> FileModel | str:
    """The parsed file, or why it was not read (`too large`, `minified`, `parse failed`, `no markup`)."""
    raw = source.read(path)
    if raw is None:
        return "deleted"
    if len(raw) > SETTINGS["max_file_bytes"]:
        return "too large"
    text = raw.decode("utf8", "replace")
    # A TSX pragma can select a terminal renderer, even inside a web monorepo.
    if re.search(r"(?m)^\s*(?:/\*+|\*|//)\s*@jsxImportSource\s+@opentui/(?:solid|react)\b", text[:2048]):
        return "terminal renderer"
    lines = text.count("\n") + 1
    if len(text) / lines > SETTINGS["minified_avg_line"]:
        return "minified"
    comp = sfc_name(path) if path.endswith((".vue", ".svelte")) else ""
    try:
        if path.endswith((".vue", ".svelte")):
            lang = "vue" if path.endswith(".vue") else "svelte"
            els, script = parse_sfc(text, lang, comp)
            imports = parse_imports(script)
        else:
            if path.endswith(JS_EXT) and not JSX_IN_JS.search(text):
                return "no markup"
            lang, els, imports = "tsx", parse_tsx(raw), parse_imports(text)
    except Exception:       # noqa: BLE001
        return "parse failed"
    return FileModel(path, els, imports, lang, text, Classifier(resolver, path, text, imports, lang))


def _record(fm: FileModel, el: El, kind: str, evidence: str, change: str = "") -> dict:
    tgt = fm.cls.target(el)
    return {"file": fm.path, "line": el.start, "end": el.end, "open_end": el.open_end, "tag": el.tag, "kind": kind,
            "evidence": evidence, "label": label_of(el), "component": el.component or "", "change": change,
            "target": f"{tgt[0]}::{tgt[1]}" if tgt else "", "not_reviewed": not_reviewed(fm.path), "as_child": "asChild" in el.attrs or "as-child" in el.attrs,
            "why": set(), "open_text": el.open_text, "_el": el}


FLOATS = re.compile(r"(?<![\w:-])(?:fixed|sticky)(?![\w-])|position\s*:\s*[\"']?(?:fixed|sticky)")


def floats(el: El) -> bool:
    """A fixed or sticky layer (Tailwind `fixed`/`sticky` without a breakpoint prefix, or an inline position)."""
    return any(FLOATS.search(str(el.attrs.get(k) or "")) for k in ("className", "class", "style", ":class"))


def _interactive(fm: FileModel, el: El) -> tuple[str, str] | None:
    c = fm.cls.classify(el)
    if c is None and el.tag in LINK_TAGS and any(HANDLER.match(k) for k in el.attrs):
        c = ("leaf", "link with a handler")
    return c


# ---------------------------------------------------------------- grouping
def group(recs: list[dict]) -> list[dict]:
    """One control, one record (see the module text). The records grouped into another are named in its `grouped`."""
    by_el = {id(r["_el"]): r for r in recs if r.get("_el") is not None}
    drop: dict[int, dict] = {}

    def ancestor_rec(r):
        p = r["_el"].parent if r.get("_el") is not None else None
        while p is not None:
            if id(p) in by_el:
                return by_el[id(p)]
            p = p.parent
        return None

    for r in recs:
        if r.get("_el") is None:
            continue
        a = ancestor_rec(r)
        fam = FAMILY_PART.match(r["tag"])
        # 1. the trigger, content or portal of a menu or dialog whose root (or trigger) is listed
        if fam and a is not None and (a["tag"] in (fam.group(1), fam.group(1) + ".Root", fam.group(1) + "Root")) and a["kind"] == "container":
            drop[id(r)] = a
            continue
        # 2. a control under a trigger that hands its behaviour to its child (asChild): one control
        if a is not None and a.get("as_child") and a["kind"] == "leaf" and r["_el"].parent is a["_el"]:
            drop[id(r)] = a
            a["label"] = a.get("label") or r.get("label") or ""
            continue
    # 3. a content listed beside its trigger in the same component (no root listed): the trigger stands for both
    trig = {(r["file"], r["component"], FAMILY_PART.match(r["tag"]).group(1)): r for r in recs
            if id(r) not in drop and FAMILY_PART.match(r["tag"]) and r["tag"].endswith("Trigger")}
    for r in recs:
        fam = FAMILY_PART.match(r["tag"])
        if id(r) not in drop and fam and not r["tag"].endswith("Trigger") and (r["file"], r["component"], fam.group(1)) in trig:
            drop[id(r)] = trig[(r["file"], r["component"], fam.group(1))]
    # 4. the inside of a local component whose usages are listed: the usages stand for it
    used = defaultdict(list)
    for r in recs:
        if r.get("target") and id(r) not in drop:
            used[r["target"]].append(r)
    inside = Counter(f'{r["file"]}::{r["component"]}' for r in recs if r.get("component") and id(r) not in drop)
    for r in recs:
        key = f'{r["file"]}::{r.get("component")}'
        if id(r) in drop or not r.get("component") or inside[key] != 1:
            continue        # a component with several controls inside: each is its own control
        users = [u for u in used.get(key) or [] if u["kind"] == "leaf"]
        if users and not any(u is r for u in users):
            drop[id(r)] = users[0]
    # 5. a usage of a local component that holds several controls, when the controls of its definition are listed too:
    #    a new usage is grouped into them; when they changed only through names the usage passes in, they are grouped
    #    into the usage (a direct edit beats one reached by following a name); an edited usage stays on its own
    defined = defaultdict(list)
    for r in recs:
        if id(r) not in drop and r.get("component"):
            defined[f'{r["file"]}::{r["component"]}'].append(r)
    for r in recs:
        if id(r) in drop or r["kind"] != "container" or not r.get("target"):
            continue
        inner = [x for x in defined.get(r["target"]) or [] if x is not r and id(x) not in drop]
        if not inner:
            continue
        derived = all(all(str(w).startswith("via ") for w in x.get("why") or ()) for x in inner)
        if derived and any(not str(w).startswith("via ") for w in r.get("why") or ()):
            for x in inner:         # the inside changed only through names the usage passes: the usage stands for it
                drop[id(x)] = r
        elif r.get("change") in ("added", "wrapped"):
            drop[id(r)] = inner[0]  # a new place for a component whose controls are listed: they stand for it
    out = []
    for r in recs:
        into = drop.get(id(r))
        while into is not None and id(into) in drop and drop[id(into)] is not r:
            into = drop[id(into)]
        if into is not None and into is not r:
            into.setdefault("grouped", []).append(f'{r["tag"]}:{r["line"]}')
            continue
        out.append(r)
    return out


# ---------------------------------------------------------------- full mode
def ui_files(source: Source) -> tuple[list[str], Counter]:
    files, skipped = [], Counter()
    for p in sorted(source.paths):
        why = skip_reason(p)
        if why is None:
            files.append(p)
        elif why != "not UI":
            skipped[why] += 1
    if len(files) > SETTINGS["max_files"]:
        skipped["over the file limit"] += len(files) - SETTINGS["max_files"]
        files = files[: SETTINGS["max_files"]]
    return files, skipped


def full(source: Source, *, grouped: bool = True) -> dict:
    """Every interactive element. {elements, files_read, files_skipped{reason: n}, usages{target: n}}."""
    resolver = Resolver(source)
    files, skipped = ui_files(source)
    routes = router_routes(source, files)
    recs, read = [], 0
    for path in files:
        fm = load_file(source, resolver, path)
        if isinstance(fm, str):
            if fm not in ("no markup", "deleted"):
                skipped[fm] += 1
            continue
        read += 1
        for el in fm.els:
            c = _interactive(fm, el)
            if c:
                recs.append(_record(fm, el, c[0], c[1]))
    return _finish(recs, routes, grouped, read, skipped, files_total=len(files), file_routes=import_routes(source, resolver, files))


def _finish(recs: list[dict], routes: dict, grouped: bool, read: int, skipped: Counter, files_total: int,
            usages: Counter | None = None, file_routes: dict | None = None) -> dict:
    usages = usages if usages is not None else Counter(r["target"] for r in recs if r.get("target"))
    if grouped:
        recs = group(recs)
    seen: Counter = Counter()
    for r in recs:
        r.pop("_el", None)
        r["why"] = sorted(r["why"]) if isinstance(r.get("why"), set) else r.get("why") or []
        r["route"] = route_of(r["file"]) or routes.get(r.get("component") or "", "") or (file_routes or {}).get(r["file"], "")
        r["uses"] = int(usages.get(f'{r["file"]}::{r["component"]}', 0)) if r.get("component") else 0
        base = element_id(r)
        seen[base] += 1
        r["element"] = base if seen[base] == 1 else f"{base} #{seen[base]}"
        r["id"] = site_id("ui", r["file"], r.get("component") or "", r["element"])     # the finding id (Contracts)
    return {"elements": recs, "files_read": read, "files_total": files_total, "files_skipped": dict(skipped),
            "usages": dict(usages)}


# ---------------------------------------------------------------- changed mode
def touched_from_git(root: Path | str, base: str, head: str | None) -> dict[str, dict]:
    """{file: {added: set, points: set}} of UI files changed between base and head (head None: the working tree).
    Whitespace-only edits are ignored; a deletion counts at the line after it."""
    args = ["git", "-C", str(root), "-c", "core.hooksPath=/dev/null", "diff", "-w", "-U0", "--no-color", "--no-renames", base]
    if head:
        args.append(head)
    out = subprocess.run(args + ["--", *[f"*{e}" for e in UI_EXT + JS_EXT + UNSUPPORTED]], capture_output=True, text=True).stdout
    files: dict[str, dict] = {}
    cur = None
    for line in out.splitlines():
        if line.startswith("+++ "):
            p = line[4:]
            cur = p[2:] if p.startswith("b/") else None
            if cur:
                files.setdefault(cur, {"added": set(), "points": set()})
        elif line.startswith("@@") and cur:
            m = re.match(r"@@ -\d+(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", line)
            start, count = int(m.group(2)), int(m.group(3) or 1)
            if count == 0:
                files[cur]["points"].add(start)
            else:
                files[cur]["added"].update(range(start, start + count))
    return files


def touched_from_ranges(changed: dict[str, list[tuple[int, int]]]) -> dict[str, dict]:
    """changed.changed_lines' {file: [(first, last)]} as touched lines."""
    return {f: {"added": {n for a, b in rs for n in range(int(a), int(b) + 1)}, "points": set()} for f, rs in changed.items()}


def changed(source: Source, touched: dict[str, dict], *, grouped: bool = True, uses: bool = True) -> dict:
    """The elements a change touches, plus (uses=True) the places that use a component whose definition changed."""
    resolver = Resolver(source)
    files, skipped = ui_files(source)
    routes = router_routes(source, files)
    recs: list[dict] = []
    changed_components: set[str] = set()
    unread: Counter = Counter()     # changed UI files whose elements are not listed, by reason (files, not elements)
    read = 0
    for path, t in sorted(touched.items()):
        why = skip_reason(path)
        if why in ("not UI", "tests"):
            continue
        if why:
            unread[why] += 1
            continue
        fm = load_file(source, resolver, path)
        if isinstance(fm, str):
            if fm not in ("no markup", "deleted"):
                unread[fm] += 1
            continue
        read += 1
        recs += _changed_in_file(fm, t, changed_components)
    if uses and changed_components:
        recs += _uses_of(source, resolver, files, changed_components, {(r["file"], r["line"]) for r in recs})
    return {**_finish(recs, routes, grouped, read, unread, files_total=len(touched), file_routes=import_routes(source, resolver, files)), "changed_components": sorted(changed_components)}


def _changed_in_file(fm: FileModel, t: dict, changed_components: set[str]) -> list[dict]:
    added = t["added"]
    lines = {n: "diff" for n in added}
    for p in t["points"]:
        lines.setdefault(p + 1, "deletion")
    found: dict = {}
    els = fm.els

    def add(el, kind, ev, change, why):
        rec = found.get((el.start, el.tag))
        if rec is None:
            rec = found[(el.start, el.tag)] = _record(fm, el, kind, ev, change)
        rec["why"].add(why)

    def visit(n, why):
        inner = None
        for el in els:
            if el.start <= n <= el.end and (inner is None or el.start >= inner.start and el.end <= inner.end):
                inner = el
        if inner is not None and inner.component:
            changed_components.add(f"{fm.path}::{inner.component}")
        # a changed layer that floats over the page (fixed or sticky): it can cover any control under it, on any page
        if inner is not None and inner.start <= n <= inner.open_end and floats(inner) and _interactive(fm, inner) is None:
            add(inner, "container", "floats over the page (fixed or sticky)",
                "added" if all(x in added for x in range(inner.start, inner.end + 1)) else "modified", why)
        # a new non-interactive wrapper around existing controls: its first interactive descendants
        if inner is not None and inner.start == n and inner.end in added and inner.end != inner.start and _interactive(fm, inner) is None:
            stack = [e for e in els if e.parent is inner]
            while stack:
                e = stack.pop()
                c = _interactive(fm, e)
                if c:
                    add(e, c[0], c[1], "wrapped", "new wrapper " + inner.tag)
                else:
                    stack.extend(x for x in els if x.parent is e)
        a = inner
        while a is not None:
            c = _interactive(fm, a)
            if c:
                in_open = a.start <= n <= a.open_end
                wholly_new = all(x in added for x in range(a.start, a.end + 1))
                if c[0] == "leaf" or in_open or wholly_new:
                    add(a, c[0], c[1], "added" if wholly_new else "modified", why)
                return True
            if a.start <= n <= a.open_end and a.tag[:1].isupper():
                return True     # a prop of a non-interactive component changed: it does not reach its ancestors
            a = a.parent
        return False

    unresolved = [n for n, why in sorted(lines.items()) if not visit(n, why)]
    # a changed constant, class string or JSX fragment kept in a variable: the markup lines that use it (one level)
    if SETTINGS["follow_identifiers"]:
        text_lines = fm.text.split("\n")
        markup = {n for el in els for n in range(el.start, el.end + 1)}
        cand = [n for n in lines if n not in markup] + [n for n in unresolved if n in markup]
        scripts = [(fm.text, 0)] if fm.lang == "tsx" else sfc_scripts(fm.text)
        for code, off in scripts if cand else ():
            try:
                names = declared_names(code, cand, off)
            except Exception:       # noqa: BLE001
                names = set()
            for nm in names:
                refs = [i + 1 for i, s in enumerate(text_lines) if (i + 1) in markup and (i + 1) not in lines
                        and re.search(rf"(?<![\w$.]){re.escape(nm)}(?![\w$])", s)]
                if 0 < len(refs) <= SETTINGS["max_refs"]:
                    for r in refs:
                        visit(r, f"via {nm}")
    # a changed line outside markup inside a component (its state, its handlers): the component changed
    if fm.lang == "tsx":
        for name, a, b in tsx_components(fm.text.encode()):
            if any(a <= n <= b for n in lines):
                changed_components.add(f"{fm.path}::{name}")
    return list(found.values())


def _uses_of(source: Source, resolver: Resolver, files: list[str], targets: set[str], have: set) -> list[dict]:
    """Elements elsewhere whose tag is a component whose definition changed (`uses a changed component`)."""
    names = {t.split("::", 1)[1] for t in targets}
    pat = re.compile(r"<\s*(" + "|".join(re.escape(n) for n in sorted(names)) + r")\b")
    out, same = [], {}
    for path in files:
        raw = source.read(path)
        if not raw or not pat.search(raw.decode("utf8", "replace")):
            continue
        fm = load_file(source, resolver, path)
        if isinstance(fm, str):
            continue
        for el in fm.els:
            tgt = fm.cls.target(el)
            if not tgt or f"{tgt[0]}::{tgt[1]}" not in targets or (path, el.start) in have:
                continue
            if tgt[0] == path and el.component == tgt[1]:
                continue        # recursion inside its own definition
            c = _interactive(fm, el)
            if not c:
                continue
            key = (f"{tgt[0]}::{tgt[1]}", re.sub(r"\s+", " ", el.open_text))
            if key in same:         # the same usage, written the same way, on another page: one record, more places
                same[key]["places"] += 1
                continue
            rec = _record(fm, el, c[0], c[1], "uses a changed component")
            rec["why"].add(f"uses {tgt[1]}")
            rec["places"] = 1
            same[key] = rec
            out.append(rec)
    return out
