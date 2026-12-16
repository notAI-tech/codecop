"""What is on each page: its charts, tables, tiles, lists and forms, and the calls that feed them (parsed, no model).

A page of the map (pages.py, spa.py) names its component file. From there the imports are followed (`spa_depth` deep)
and every visual file on the way (JSX, an Angular component with its template, Vue, Svelte) is read for the blocks a
person would notice:
- a block starts at a title: a heading or card title (`<h2>`, `<CardTitle>`, `<mat-card-title>`), a `title=` /
  `heading=` on a component, or a translated one (`{t('title')}` with `useTranslations('Ns')`, looked up in the
  project's English messages file); it runs to the next title of the file;
- its kind comes from what the block holds: a chart element (`<..Chart>`, `<canvas>`, `new Chart(`), a table (`<table>`,
  `<DataGrid>`, `mat-table`, `useReactTable(`), a tile (`<Stat..>`, `<Metric..>`), a form (`<form>`, `onSubmit=`,
  `(ngSubmit)`), a list (`.map(.. => <`, `*ngFor`, `@for`). A titled block holding none of these is not listed; a file
  that holds one and has no title is one block named after the file, or by the `aria-label` of its own section;
- what the lines hold is weighed, not only matched: a `.map(` that makes objects or placeholder rows (`[0, 1, 2].map(`)
  is not a list; a tile component inside a loop over data is a row's cell; rows with a bar sized by data
  (`style={{ width: `${..}%` }}`, drawn there or by the component a row renders) are a chart; a row of plain column
  headings above a loop of rows is a table; a loop over a written-out list (`[..].map(`, `ITEMS.map(`) that renders a
  label and a formatted number each is tiles; a mark of an `<svg>` placed by data inside a loop, or an element imported
  from a charting package, is a chart;
- lines that hold none of these take the kind of what the components they render draw, two components deep: one defined
  in the same file, or an imported file with no titled block of its own. A titled component seen only this way and
  handed one row's data (`<Links title="Top users" links={row.users} />`) is a part of that row, not a block;
- its labels are the literal texts in it (column headers, `label=`), kept for wording, each with its line;
- a stat tile has no heading: a component given a label and a value prop (`<X label="Spend" value={..}>`, or an object
  `{label: "Spend", value: expr}` in a visual file) and nothing a person types into is a block of kind tile, named by
  its label. It is a chart or a table when the component draws one. It is not a block when it is a cell of a row: inside
  a loop over data and reading the loop's item, reading a name that says one row (`row.x`, `item.x`), or handed to a
  card whose own title is read off the same record (`<Card title={top.name} stats={[{label: "..", value: top.x}]}>`).
The calls of a block are the page's calls made in its file, or in a hook file that file imports; an Angular call is
given to the component class on its call path. Which call feeds which block is followed by name (flow.py): the names a call's
result is given, the names made from them, what a hook returns, the props handed to a component. A block gets the calls
whose result its own lines read. Failing that, a file that holds one block and makes its own calls feeds that block, and a
page with exactly one data call may hand it down (`handed`); otherwise the block gets no call and says which of the
page's N calls feeds it is not known: a line is never drawn from a route the block merely shares a page with.
Files reached from more than `shell_share` of the pages (the app shell) are left out of every page. A file-named block
of the page's own file whose lines hold at most a list, on a page that lists blocks of the files it renders, is the
wrapper around them and is not listed. A block that shows the same component under the same name as a block of the
section's layout (the first page, when it holds the outlet) is listed once, there.
The page's own name is its nav label (a link or menu item to its route), else its title, else the route.

Stored at `product.components`: {"pages": [{"page", "name", "name_from", "blocks": [BLOCK]}], "stats": {...}}
BLOCK = {"file", "line", "name", "name_from", "kind", "labels": [[text, line]], "routes": [entry id], "calls":
[[op, at]], "outside": n, "handed": bool}
Object tiles also record `value_span`, the half-open character offsets of the value within the file.
"""

from __future__ import annotations

import json
import os
import re
from collections import defaultdict
from pathlib import Path

from .flow import _close, _split
from .model import Map

VISUAL = (".tsx", ".jsx", ".vue", ".svelte")
CODE = VISUAL + (".ts", ".js", ".mjs")
SKIP = re.compile(r"(^|/)(node_modules|dist|build|\.next|coverage|vendor|__tests__|__mocks__|e2e|stories)(/|$)|\.(test|spec|stories|d)\.\w+$")
IMPORT = re.compile(r"""(?:\bfrom\s*|\bimport\s*\(\s*|\bimport\s+)["']([^"']+)["']""")
HEAD = r"h[1-4]|CardTitle|DialogTitle|SectionTitle|PanelTitle|SheetTitle|AlertTitle|mat-card-title|legend|caption"
T_TEXT = re.compile(rf"<({HEAD})\b[^>]*>\s*(?:<[^>]+>\s*)*([^<>{{}}\n]{{2,70}}?)\s*<")
T_I18N = re.compile(rf"<({HEAD})\b[^>]*>\s*\{{\s*(t\w*)\(\s*[\"']([\w.\-]+)[\"']")
T_PROP = re.compile(r"""<([A-Z][\w.]*)\b[^<>]*?\b(?:title|heading|header)=(?:"([^"{}]{2,70})"|'([^'{}]{2,70})'|\{\s*["'`]([^"'`{}$]{2,70})["'`]\s*\})""")
T_PROP_I18N = re.compile(r"""<([A-Z][\w.]*)\b[^<>]*?\b(?:title|heading|header)=\{\s*(t\w*)\(\s*["']([\w.\-]+)["']""")
NOT_A_BLOCK = re.compile(r"Button|Icon|Tooltip|Link$|Input|Select|Option|Tab$|MenuItem|Badge|Chip|Avatar|Image|Dialog$|Modal$|Popover|Trigger|Head$|Helmet|"
                         r"Empty|Error|Alert|Notice|Banner|Skeleton|Loading|Placeholder|Fallback|Toast|Confirm")
# the title of an empty, loading or failed state is not what the block is called
NOT_A_TITLE = re.compile(r"^(no|nothing|loading|error|failed|unable|oops|sorry)\b|could not|couldn.t|cannot|can.t|unavailable|not found|not available|"
                         r"went wrong|try again|are you sure|\?$|…$|\.\.\.$", re.I)
LABEL = re.compile(r"""\b(?:label|title|header|headerName|Header|caption|name)\s*[=:]\s*\{?\s*["'`]([A-Za-z][^"'`{}$\n]{1,48})["'`]|<th\b[^>]*>\s*([^<>{}\n]{2,48}?)\s*</th>""")
NS = re.compile(r"""use(?:Translations|Translation)\(\s*["']([\w.\-]+)["']""")
KINDS = (
    ("chart", re.compile(r"<\w*Chart\w*[\s/>]|<(?:Sparkline|Histogram|Heatmap|Gauge|Treemap|Sankey)\w*[\s/>]|\bnew Chart\(|<canvas\b|\becharts\b|<(?:ngx-charts|apx-chart)[\w-]*")),
    ("table", re.compile(r"<table\b|<Table\w*[\s/>]|<DataTable\b|<DataGrid\b|<AgGridReact\b|\bmat-table\b|\buseReactTable\(|<thead\b")),
    ("tile", re.compile(r"<\w*(?:Stat|Metric|Kpi|KPI|Tile|Scorecard|BigNumber|Headline)\w*[\s/>]")),
    ("form", re.compile(r"<form\b|<Form\b|\bonSubmit=|\buseForm\(|\(ngSubmit\)|\[formGroup\]|\bhandleSubmit\(")),
    ("list", re.compile(r"\.map\(\s*(?:async\s*)?\(?[\w{}\[\],:\s]*\)?\s*=>\s*[({<]|\*ngFor=|@for\s*\(")),
    # a titled card that holds none of the above and shows a formatted number
    ("tile", re.compile(r"\b(?:formatCurrency|formatNumber|formatAmount|formatMoney|formatPercent\w*|toLocaleString|toFixed)\(|\bIntl\.NumberFormat\b|\|\s*(?:number|currency|percent)\b")),
)
ORDER = ("chart", "table", "tile", "form", "list")       # which kind a block is when its parts are of several
# an element of a charting package is a chart whatever it is called (`<ResponsiveBar>`, `<VictoryLine>`)
CHART_LIB = re.compile(r"""\bimport\s+(?!type\b)(?:(\w+)\s*,?\s*)?(?:\{([^}]*)\})?\s*from\s*["'](?:recharts|victory|@nivo/[\w-]+|@visx/[\w-]+|react-chartjs-2|"""
                       r"""echarts-for-react|highcharts-react-official|react-apexcharts|react-plotly\.js|@mui/x-charts[\w/-]*|@ant-design/(?:plots|charts)|"""
                       r"""react-vis|react-google-charts|@carbon/charts-react|vue-chartjs|vue-echarts)["']""")
MARK = re.compile(r"<(?:rect|circle|line|path|polyline|polygon|ellipse)\b[^<>]*?\b(?:x|y|x1|x2|y1|y2|cx|cy|r|width|height|d|points)=\{")     # placed by data
BAR = re.compile(r"""style=\{\{[^{}]*\b(?:width|height)\s*:\s*(?:`[^`]*\$\{[^`]*%`|[^,{}]*\+\s*["']%["'])""")      # a bar sized by data
GRID = re.compile(r"(?:<(span|div|p|dt)\b[^<>]*>\s*[A-Z][^<>{}]{0,30}</\1>\s*){3,}")        # a row of plain column headings
LOOP = re.compile(r"\.(?:map|flatMap)\(\s*(?:async\s*)?\(?([\w$\[\]{},:\s]*)\)?\s*=>")
COMP = re.compile(r"<([A-Z]\w*)[\s/>]")
ARIA = re.compile(r"""<([A-Za-z][\w.]*)\b[^<>]*?\baria-label=(?:"([^"{}]{2,70})"|'([^'{}]{2,70})')""")
NOT_STAT = re.compile(r"Stat(?:us|e|ic|ion)")         # `<StatusBadge>`, `<EmptyState>`: not a stat
ROW_NAME = re.compile(r"(?<![\w$.])(?:row|item|entry|record)\b")        # a name that says one row of a list
ROW_CALLBACK = re.compile(r"\.(?:reduce(?:Right)?|filter|map|flatMap)\(\s*(?:\(([\w$,\s]+)\)|([\w$]+))\s*=>")
CARD_OF = re.compile(r"\b(?:title|headline|heading)=\{\s*([A-Za-z_$][\w$]*)\??\.")       # a card titled by a record's own name
# a stat tile: a component given a label and a value and nothing a person types into
TILE_LABEL = re.compile(r"""\b(?:label|title|name|heading)=(?:"([^"{}]{2,60})"|'([^'{}]{2,60})'|\{\s*["'`]([^"'`{}$]{2,60})["'`]\s*\})""")
TILE_LABEL_I18N = re.compile(r"""\b(?:label|title|name|heading)=\{\s*(t\w*)\(\s*["']([\w.\-]+)["']""")
TILE_VALUE = re.compile(r"\b(?:value|amount|count|total|number|metric|stat|current|figure)=\{")
NOT_TILE = re.compile(r"\b(?:onChange|onValueChange|onInput|onCheckedChange|checked|placeholder|options|htmlFor|href|to|type)=")
NOT_TILE_TAG = re.compile(r"Field|Slider|Switch|Checkbox|Radio|Toggle|Picker|Text|Form|Label|Column|Cell|Row$|Item$|Provider|Route")
TILE_OBJ = re.compile(r"""\{[^{}]{0,160}?\b(?:label|title)\s*:\s*["'`]([^"'`$]{2,60})["'`][^{}]{0,200}?\bvalue\s*:\s*(?!["'`\d]|true\b|false\b|null\b)\S""")
NS_VAR = re.compile(r"""\b(?:const|let)\s+(\w+)\s*=\s*(?:await\s+)?(?:useTranslations|getTranslations|useTranslation)\(\s*["']([\w.\-]+)["']""")
NAV_LINK = re.compile(r"""\b(?:to|href|routerLink)=\{?\[?["'`](/[^"'`{}$]*)["'`]\]?\}?[^>]*>\s*(?:<[^>]+>\s*)*([^<>{}\n]{2,40}?)\s*<""")
NAV_OBJ = re.compile(r"""\b(?:to|href|path|url|route|link)\s*:\s*["'`](/[^"'`$]*)["'`][^{}]{0,160}?\b(?:label|title|name|text)\s*:\s*["'`]([^"'`$]{2,40})["'`]"""
                     r"""|\b(?:label|title|name|text)\s*:\s*["'`]([^"'`$]{2,40})["'`][^{}]{0,160}?\b(?:to|href|path|url|route|link)\s*:\s*["'`](/[^"'`$]*)["'`]""")
# tiles made from a list of metric definitions: `METRICS.map(item => ({ label: item.label, value: <from data> }))`
MAP_TILE = re.compile(r"\b(\w+)\.map\(\s*\(?\s*(\w+)\s*\)?\s*=>\s*\(?\s*\{\s*(?:[^{}]{0,200}?[,\s])?(?:label|title)\s*:\s*\2\.(\w+)\s*,")
CONTAINER = re.compile(r"(?:Card|[Ss]ection|Panel|Paper|Widget|Dialog|Drawer|Sheet|Modal|Fieldset)$|^(?:article|fieldset|details|aside|form|Form)$")
LANDMARK = re.compile(r"(?:[Ss]ection|Panel|Dialog|Drawer|Sheet|Modal)$|^(?:article|aside|main|figure)$")
FORM_TAG = re.compile(r"<(?:form|Form)\b")
FRAME = re.compile(r"<Outlet\b|<router-outlet\b")
JSX_TAG = re.compile(r"(?<![\w$)\]])<(/?)([A-Za-z][\w.\-]*)")
VOID = {"br", "img", "input", "hr", "meta", "link", "col", "source", "area", "wbr"}
INFRA = re.compile(r"(Guard|Service|Interceptor|Resolver|Store|Effects|Client|Api|Module)$")
SHELL_SHARE = 0.3       # a file reached from more than this share of the pages is the app shell, not a page's own
MAX_LABELS = 14
TITLE_NEAR = 600        # characters from the start of a card or section to its title: further in, the title is not that container's own
MAX_SOURCES = 3         # data calls one block may read; a span that reads more is several things, and gets none


def _outside_callbacks(text: str) -> str:
    """A tile can sum every row. Only a free row name makes it a cell of an enclosing list."""
    if not ROW_NAME.search(text):
        return text
    for match in reversed(list(ROW_CALLBACK.finditer(text))):
        bound = {name.strip() for name in (match[1] or match[2]).split(",")}
        start = text.index("(", match.start()) + 1
        end = _close(text, start - 1) - 1
        # The initial accumulator is outside the callback's scope.
        first = (_split(text[start:end]) or [""])[0]
        end = text.index(first, start) + len(first)
        text = text[:start] + ROW_NAME.sub(lambda m: " " * len(m[0]) if m[0] in bound else m[0], text[start:end]) + text[end:]
    return text


def _tag_end(t: str, i: int, most: int = 1500) -> int:
    """The `>` that ends the opening tag whose name ends at i (braces counted: a `>` inside `{..}` is not its end)."""
    end, depth = i, 0
    while end < len(t) and end - i < most:
        ch = t[end]
        depth += ch == "{"
        depth -= ch == "}"
        if ch == ">" and depth <= 0 and t[end - 1] != "=":
            break
        end += 1
    return end


def _elements(t: str) -> list[tuple[int, int, str]]:
    """(start of the opening tag, end of the closing tag, tag) of each element of a visual file that has children."""
    stack: list[tuple[str, int]] = []
    out = []
    for mm in JSX_TAG.finditer(t):
        name = mm.group(2)
        if mm.group(1):
            for i in range(len(stack) - 1, -1, -1):
                if stack[i][0] == name:
                    end = t.find(">", mm.end())
                    out.append((stack[i][1], end + 1 if end >= 0 else mm.end(), name))
                    del stack[i:]
                    break
            continue
        end = _tag_end(t, mm.end())
        if t[end - 1:end] != "/" and name not in VOID:
            stack.append((name, mm.start()))
    return out


def _open(t: str, j: int, most: int = 4000) -> int:
    """The position of the bracket that the one at j closes."""
    depth, i = 0, j
    while i > 0 and j - i < most:
        depth += t[i] in ")]}"
        depth -= t[i] in "([{"
        if depth <= 0:
            break
        i -= 1
    return i


def _said(t: str) -> str:
    """The name a file with no title gives itself: the `aria-label` of the section that is most of what it renders."""
    els = _elements(t)
    most = (max(x[1] for x in els) - min(x[0] for x in els)) / 2 if els else 0
    for mm in ARIA.finditer(t):
        el = next((x for x in els if x[0] == mm.start()), None)
        if el and el[1] - el[0] >= most and LANDMARK.search(mm.group(1)) and not NOT_A_TITLE.search(mm.group(2) or mm.group(3)):
            return (mm.group(2) or mm.group(3)).strip()
    return ""


def _words(name: str) -> str:
    stem = re.sub(r"\.(component|page|view)$", "", os.path.splitext(os.path.basename(name))[0])
    text = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", stem)
    text = re.sub(r"[-_\s]+", " ", text).strip().lower()
    return text[:1].upper() + text[1:]


class _Repo:
    def __init__(self, root: Path):
        self.root = root
        self.files = []
        for d, dirs, names in os.walk(root):
            dirs[:] = [x for x in dirs if x not in ("node_modules", ".git", "dist", "build", ".next", "target", "vendor", "data", "envs")]
            for n in names:
                rel = os.path.join(d, n)[len(str(root)) + 1:]
                if n.endswith(CODE + (".html", ".json")) and not n.startswith(".env") and not SKIP.search(rel):
                    self.files.append(rel)
        from ..discover.tsresolve import Resolver
        self.res = Resolver(root, [f for f in self.files if f.endswith(CODE)])
        self._text: dict[str, str] = {}
        self._deps: dict[str, list[str]] = {}
        self._msgs: dict | None = None
        self._blocks: dict[str, list[dict]] = {}
        self._classes: dict[str, list[str]] = {}
        self._facts: dict = {}
        self.absorbed: set[str] = set()        # a file with no title of its own, shown under the titled block that renders it
        self._nav: dict[str, tuple[str, str]] | None = None
        self._parts: dict = {}          # per file: its imports, loops, own components, charting elements; per component: what it draws

    def text(self, rel: str) -> str:
        if rel not in self._text:
            try:
                t = (self.root / rel).read_text(errors="replace")
            except OSError:
                t = ""
            if rel.endswith(".ts"):         # an Angular component: its template is part of what it shows
                mm = re.search(r"""templateUrl\s*:\s*["'`]([^"'`]+)["'`]""", t)
                if mm:
                    try:
                        t += "\n" + (self.root / os.path.dirname(rel) / mm.group(1)).read_text(errors="replace")
                    except OSError:
                        pass
            self._text[rel] = t if len(t) < 600_000 else ""
        return self._text[rel]

    def facts(self, rel: str):
        """What the file declares, returns and hands down as props (flow.py), read once."""
        if rel not in self._facts:
            from .flow import FileFacts
            self._facts[rel] = FileFacts(self.text(rel), lambda spec, rel=rel: self.res.resolve(rel, spec))
        return self._facts[rel]

    def classes(self, rel: str) -> list[str]:
        if rel not in self._classes:
            self._classes[rel] = re.findall(r"\bexport\s+class\s+(\w+)", self.text(rel)) if rel.endswith(".ts") else []
        return self._classes[rel]

    def visual(self, rel: str) -> bool:
        return rel.endswith(VISUAL) or (rel.endswith(".ts") and "@Component" in self.text(rel))

    def deps(self, rel: str) -> list[str]:
        if rel not in self._deps:
            got = [self.res.resolve(rel, s) for s in IMPORT.findall(self.text(rel))]
            self._deps[rel] = [g for g in dict.fromkeys(got) if g and not g.endswith(".d.ts") and not SKIP.search(g)]
        return self._deps[rel]

    def message(self, ns: str, key: str) -> str:
        """A translated text: the key under its namespace in the project's English messages file."""
        if self._msgs is None:
            self._msgs = {}
            for f in sorted(self.files):
                if re.search(r"(^|/)(messages|locales?|i18n|lang|translations)/(en([-_]\w+)?(/\w+)?|[\w-]*\ben\b[\w-]*)\.json$", f, re.I):
                    try:
                        got = json.loads((self.root / f).read_text(errors="replace"))
                    except (OSError, ValueError):
                        continue
                    if isinstance(got, dict):
                        self._msgs = got
                        break
        node = self._msgs
        for part in [p for p in (ns + "." + key if ns else key).split(".") if p]:
            node = node.get(part) if isinstance(node, dict) else None
        return node if isinstance(node, str) and 1 < len(node) <= 70 else ""

    def nav(self) -> dict[str, tuple[str, str]]:
        """route -> (label, file:line): a link or a menu item to the route, with its text."""
        if self._nav is None:
            self._nav = {}
            for f in self.files:
                if not f.endswith(CODE + (".html",)):
                    continue
                t = self.text(f)
                if "href" not in t and "to=" not in t and "routerLink" not in t and "path" not in t:
                    continue
                for mm in list(NAV_LINK.finditer(t)) + list(NAV_OBJ.finditer(t)):
                    g = [x for x in mm.groups() if x]
                    route, label = (g[0], g[1]) if g[0].startswith("/") else (g[1], g[0])
                    if re.search(r"[A-Za-z]", label) and not re.search(r"[{}<>=]", label):
                        self._nav.setdefault(route.rstrip("/") or "/", (label.strip(), f"{f}:{t.count(chr(10), 0, mm.start()) + 1}"))
        return self._nav

    def imports(self, rel: str) -> dict[str, str]:
        """An imported name -> the file it comes from."""
        if ("imports", rel) not in self._parts:
            imported: dict[str, str] = {}
            for mm in re.finditer(r"""\bimport\s+(?:(\w+)\s*,?\s*)?(?:\{([^}]*)\})?\s*from\s*["']([^"']+)["']""", self.text(rel)):
                g = self.res.resolve(rel, mm.group(3))
                for n in [mm.group(1)] + [x.split(" as ")[-1].strip() for x in (mm.group(2) or "").split(",")]:
                    if g and n:
                        imported[n] = g
            self._parts["imports", rel] = imported
        return self._parts["imports", rel]

    def loops(self, rel: str) -> list[tuple]:
        """Each `.map(` callback of a file: (start, end, over a written-out list, placeholder rows, the item's names, makes
        tiles, renders markup). A written-out list (`[..].map(`, `ITEMS.map(`, a name declared as `[..]`) holds
        definitions, not data; one rendered as a label and a formatted number each makes tiles."""
        if ("loops", rel) not in self._parts:
            t, out = self.text(rel), []
            for mm in LOOP.finditer(t):
                end, p = _close(t, t.index("(", mm.start())), mm.start()
                while p and t[p - 1].isspace():
                    p -= 1
                head, body = t[max(0, p - 80):p], t[mm.end():end]
                name = re.search(r"(?<![\w$.])([A-Za-z_$][\w$]*)$", head)
                decl = re.search(rf"\b(?:const|let|var)\s+{re.escape(name.group(1))}\b[^=\n]*=\s*\[(?!\s*(?:\.\.\.|\]))", t) if name else None
                arr = t[_open(t, p - 1):p] if head.endswith("]") else t[decl.end() - 1:_close(t, decl.end() - 1)] if decl else ""
                fixed, markup = bool(arr and not re.match(r"\[\s*\.\.\.", arr)) or bool(name and name.group(1).isupper()), bool(JSX_TAG.search(body))
                out.append((mm.start(), end, fixed, bool(re.search(r"(?:\[[\d\s,]*\]|\bArray(?:\.from)?\([^()]*\)\]?)$", head) or re.match(r"\s*_\s*[,)]", mm.group(1) + ")")),
                            set(re.findall(r"[A-Za-z_$][\w$]*", mm.group(1))),
                            fixed and markup and bool(KINDS[5][1].search(arr + body) and (TILE_OBJ.search(arr) or re.search(r"\.(?:label|title)\b", body))), markup))
            self._parts["loops", rel] = out
        return self._parts["loops", rel]

    def local(self, rel: str) -> dict[str, tuple[int, int]]:
        """The components a file defines itself: name -> the characters of its function."""
        if ("local", rel) not in self._parts:
            t = self.text(rel)
            tops = [mm.start() for mm in re.finditer(r"(?m)^(?:export\s+|default\s+|async\s+)*(?:function|const|class|type|interface|enum)\b", t)] + [len(t)]
            self._parts["local", rel] = {mm.group(1): (mm.start(), next(x for x in tops if x > mm.start())) for mm in
                                         re.finditer(r"(?m)^(?:export\s+|default\s+|async\s+)*(?:function|const)\s+([A-Z]\w*)\b(?=\s*[(<:=])", t)}
        return self._parts["local", rel]

    def draws(self, rel: str, tag: str, depth: int = 2) -> tuple[str, bool]:
        """(kind, holds a bar sized by data) of a component a file renders: one the file defines, or an imported file with
        no titled block of its own (a file with titles lists its own blocks). A card or a section is the frame around what
        a block shows, not what it shows."""
        key = ("draws", rel, tag, depth)
        if key not in self._parts:
            self._parts[key] = ("", False)          # a component that renders itself: no second pass
            at, g = self.local(rel).get(tag), self.imports(rel).get(tag)
            if not NOT_A_BLOCK.search(tag) and not CONTAINER.search(tag) and (at or (g and g != rel and self.visual(g) and not any(x["name_from"] == "title" for x in self.blocks(g)))):
                # a file named after the component is that component; one of several a shared file exports is its own function
                whole = at is None and (tag not in self.local(g) or re.sub(r"\W|_", "", os.path.splitext(os.path.basename(g))[0]).lower() == tag.lower())
                f, (a, b) = (rel, at) if at else (g, (0, len(self.text(g))) if whole else self.local(g)[tag])
                self._parts[key] = (self.kind_of(f, a, b, depth - 1, False), bool(BAR.search(self.text(f), a, b)))
        return self._parts[key]

    def kind_of(self, rel: str, a: int, b: int, depth: int = 2, number: bool = True) -> str:
        """What characters a..b of a file are: by what they hold, failing that by what the components they render draw
        (`depth` components deep), failing that (`number`) a tile when they show a formatted number and loop over nothing."""
        t, rx = self.text(rel), dict(KINDS[:5])
        if ("lib", rel) not in self._parts:         # the elements this file takes from a charting package
            names = [n for mm in CHART_LIB.finditer(t) for n in [mm.group(1)] + [x.split(" as ")[-1].strip() for x in (mm.group(2) or "").split(",")] if n]
            self._parts["lib", rel] = re.compile(r"<(?:%s)[\s/>]" % "|".join(map(re.escape, names))) if names else None
        lib = self._parts["lib", rel]
        loops = [x for x in self.loops(rel) if a <= x[0] < b and not x[3]]
        rows = [x for x in loops if not x[2]]           # loops over data: what sits inside is a row's cell
        within = lambda pos, xs: any(x[0] <= pos < x[1] for x in xs)        # noqa: E731
        if rx["chart"].search(t, a, b) or (lib and lib.search(t, a, b)) or any(MARK.search(t, x[0], min(x[1], b)) for x in loops):
            return "chart"
        grid = GRID.search(t, a, b)
        if rx["table"].search(t, a, b) or (grid and any(x[0] > grid.start() for x in rows)):
            return "table"
        kids = [(mm.start(), self.draws(rel, mm.group(1), depth)) for mm in COMP.finditer(t, a, b)] if depth > 0 else []
        if any(BAR.search(t, x[0], min(x[1], b)) for x in loops) or any(k[1] for pos, k in kids if within(pos, loops)):
            return "chart"          # a bar list: rows with a bar sized by data
        if any(x[5] for x in loops) or any(not NOT_A_BLOCK.search(mm.group()) and rx["tile"].match(NOT_STAT.sub("", mm.group())) and not within(mm.start(), rows)
                                           for mm in rx["tile"].finditer(t, a, b)):
            return "tile"
        if rx["form"].search(t, a, b):
            return "form"
        if any(x[6] for x in loops) or any(not mm.group().startswith(".") for mm in rx["list"].finditer(t, a, b)):
            return "list"
        got = {k[0] for pos, k in kids if not within(pos, rows)}
        return next((k for k in ORDER if k in got), "") or \
            ("tile" if number and KINDS[5][1].search(t, a, b) and not rx["list"].search(t, a, b) else "")

    def blocks(self, rel: str) -> list[dict]:
        """The titled blocks of one visual file that hold a chart, table, tile, form or list."""
        if rel in self._blocks:
            return self._blocks[rel]
        self._blocks[rel] = []          # a file that renders itself: no second pass
        t = self.text(rel)
        ns = NS.search(t).group(1) if NS.search(t) else ""
        imported = self.imports(rel)
        titles: list[tuple[int, str, str]] = []
        parts: set[int] = set()         # a titled component handed one row's data
        rows = [x for x in self.loops(rel) if not x[2] and not x[3]]
        # a cell of a row, not a block: it reads the item of the loop over data it sits in, or a name that says one row
        def cell(pos: int, value: str) -> bool:
            free = _outside_callbacks(value)
            return bool(ROW_NAME.search(free)) or any(x[0] <= pos < x[1] and x[4] & set(re.findall(r"[A-Za-z_$][\w$]*", free)) for x in rows)
        for mm in T_TEXT.finditer(t):
            if re.search(r"[A-Za-z]", mm.group(2)):
                titles.append((mm.start(), mm.group(2).strip(), "title"))
        nsvar = dict(NS_VAR.findall(t))         # the translator's variable -> its namespace (a file may hold several)

        def said(var: str, key: str) -> str:
            return self.message(nsvar.get(var, ns), key) or next((x for x in (self.message(n, key) for n in nsvar.values()) if x), "") \
                or self.message("", key)
        for rx in (T_I18N, T_PROP_I18N):
            for mm in rx.finditer(t):
                if rx is T_PROP_I18N and NOT_A_BLOCK.search(mm.group(1)):
                    continue
                text = said(mm.group(2), mm.group(3))
                if text:
                    titles.append((mm.start(), text, "title"))
        for mm in T_PROP.finditer(t):
            text = next(x for x in mm.groups()[1:] if x)
            if not NOT_A_BLOCK.search(mm.group(1)) and re.search(r"[A-Za-z]", text):
                titles.append((mm.start(), text.strip(), "title"))
                if cell(mm.start(), t[mm.end(1):_tag_end(t, mm.end(1))]):
                    parts.add(mm.start())
        titles = sorted(x for x in set(titles) if not NOT_A_TITLE.search(x[1]))
        spans = [(pos, titles[i + 1][0] if i + 1 < len(titles) else len(t), text, how) for i, (pos, text, how) in enumerate(titles)]
        if not spans or spans[0][0] > 0:
            spans.insert(0, (0, spans[0][0] if spans else len(t), "", "file"))       # what comes before the first title
        out = []
        els = _elements(t) if titles else []
        for a, b, text, how in spans:
            if how != "file":       # the block is the card, section or panel around its title; failing that, the smallest
                around = sorted((x for x in els if x[0] <= a < x[1] and x[1] < b), key=lambda x: x[1] - x[0])       # element that holds a chart, table, tile, form or list
                holds = lambda x: any(rx.search(t, a, x[1]) for _, rx in KINDS)     # noqa: E731
                box = next((x for x in around if CONTAINER.search(x[2]) and a - x[0] <= TITLE_NEAR and holds(x)), None) or \
                    next((x for x in around[:5] if holds(x)), None)
                if box:
                    b = box[1]
                # its own card or section, when what that holds is seen only through the components it renders: the kind is read
                # there (the block's lines, labels and fields stay as they were read)
                own = next((x for x in around if CONTAINER.search(x[2]) and a - x[0] <= TITLE_NEAR and x[1] < b and self.kind_of(rel, a, x[1])), None)
            else:
                box = own = None
            held = []
            if how != "file" and box:       # a component with one block of its own, rendered inside this titled block, is part of it
                for tag in dict.fromkeys(re.findall(r"<([A-Z]\w*)[\s/>]", t[a:b])):
                    g = imported.get(tag)
                    if g and g != rel and self.visual(g) and not NOT_A_BLOCK.search(tag) and len([x for x in self.blocks(g) if x["name_from"] != "label"]) == 1:
                        held.append(g)
            body = t[a:b]
            kind = next((k for k, rx in KINDS if rx.search(body)), "")
            frame = bool(FRAME.search(body))        # the block holds the page's outlet: the frame around the pages, not a data block
            labels, uses = [], []
            if not kind and text:           # a titled block that only renders another component: that component's kind
                for tag in dict.fromkeys(re.findall(r"<([A-Z]\w*)[\s/>]", body)):
                    g = imported.get(tag)
                    child = [x for x in self.blocks(g) if x["name_from"] == "file"] if g and g != rel and self.visual(g) else []
                    if child and NOT_A_BLOCK.search(tag):
                        self.absorbed.add(g)        # a button or a dialog the block opens goes with it, but is not what the block is
                        continue
                    if child:
                        kind, labels = child[0]["kind"], [[x[0], x[1], g] for x in child[0]["labels"]]
                        self.absorbed.add(g)
                        uses.append(g)
                        break
            if not kind and a in parts:
                continue        # seen only through the component it renders, and that shows one row's data: a part of that row
            # what the lines hold, weighed, and what their components draw; a title alone keeps the kind first read, and the
            # kind of the one component it only renders when that draws more than is seen from here
            seen = self.kind_of(rel, a, own[1] if own else b) if how != "file" else kind and self.kind_of(rel, a, b)
            kind = seen if how == "file" or (seen and not uses) else min((k for k in (seen, kind) if k), key=ORDER.index, default="")
            if not kind:
                continue
            if how != "file" and any(x[0] < a < x[1] and FORM_TAG.match(t, x[0]) for x in els):
                kind = "form"           # a titled section inside a form is part of the form
            for mm in LABEL.finditer(body):
                lab = (mm.group(1) or mm.group(2)).strip()
                if lab != text and lab not in [x[0] for x in labels] and re.search(r"[a-z]", lab) and len(labels) < MAX_LABELS \
                        and not NOT_A_TITLE.search(lab) and not re.match(r"(?i)(refreshing|reading|saving|searching|fetching)\b", lab):
                    labels.append([lab, t.count("\n", 0, a + mm.start()) + 1])
            out.append({"file": rel, "line": t.count("\n", 0, a) + 1, "name": text or _said(t) or _words(rel), "name_from": how, "kind": kind, "labels": labels,
                        "uses": list(dict.fromkeys(uses + held)), "span": [a, b], **({"frame": True} if frame else {}), **({"holds": held} if held else {}),
                        **({"wraps": True} if how == "file" and self.kind_of(rel, a, b, 0) in ("", "list") else {})})
        tiles: list[tuple[int, str, int]] = []
        values: dict[int, list[int]] = {}
        cards: list[tuple[int, int, set]] = []         # a card titled by a record's own name: what it is handed describes that record
        drawn: dict[int, str] = {}
        for mm in re.finditer(r"<([A-Z][\w.]*)\b", t):
            end = _tag_end(t, mm.end())
            attrs = t[mm.end():end]
            if CARD_OF.search(attrs):
                cards.append((mm.start(), end, set(CARD_OF.findall(attrs))))
            if NOT_A_BLOCK.search(mm.group(1)) or NOT_TILE_TAG.search(mm.group(1)):
                continue
            if not TILE_VALUE.search(attrs) or NOT_TILE.search(attrs) or cell(mm.start(), attrs):
                continue
            if self.draws(rel, mm.group(1).split(".")[0])[0] in ("chart", "table"):       # the component given the label draws a chart or a table
                drawn[mm.start()] = self.draws(rel, mm.group(1).split(".")[0])[0]
            lab = TILE_LABEL.search(attrs)
            text = next((x for x in lab.groups() if x), "") if lab else ""
            if not text:
                li = TILE_LABEL_I18N.search(attrs)
                text = said(li.group(1), li.group(2)) if li else ""
            if text:
                tiles.append((mm.start(), text.strip(), end))
        if rel.endswith(VISUAL):
            from .clientcalc import _strip
            for mm in TILE_OBJ.finditer(t):
                # Stop at the end of the value. A fixed window can pick up a sibling's data or cut off a formula.
                start = mm.end() - 1
                tail = _strip(t[start:_close(t, mm.start()) - 1])
                value = (_split(tail) or [""])[0]
                if not value or cell(mm.start(), value):
                    continue
                if any(a < mm.start() < b and names & set(re.findall(r"[A-Za-z_$][\w$]*", value)) for a, b, names in cards):
                    continue
                start += tail.index(value)
                values[mm.start()] = [start, start + len(value)]
                tiles.append((mm.start(), mm.group(1).strip(), start + len(value)))
            for mm in MAP_TILE.finditer(t):        # one tile per entry of the list the tiles are made from, named by its label
                end = _close(t, t.index("(", mm.start()))
                item = re.escape(mm.group(2))
                if not re.search(rf"\bvalue\s*:\s*(?!{item}\.\w+\s*[,}}\n])", t[mm.end():end]):
                    continue        # the value is the entry's own constant: options of a control, not tiles
                for g in (rel, imported.get(mm.group(1))):
                    lm = re.search(rf"\b(?:const|let|var)\s+{re.escape(mm.group(1))}\b[^=\n]*=\s*\[", self.text(g)) if g else None
                    if lm:
                        arr = self.text(g)[lm.end() - 1:_close(self.text(g), lm.end() - 1)]
                        labs = re.findall(rf"""\b{re.escape(mm.group(3))}\s*:\s*["'`]([^"'`$]{{2,60}})["'`]""", arr)[:8]
                        tiles += [(mm.start() + k, lab.strip(), end) for k, lab in enumerate(labs)]
                        break
        have = {x["name"] for x in out}
        for pos, text, end in sorted(set(tiles))[:12]:
            # Standalone status labels can name counts. Continue to exclude error messages like "Failed to load".
            status = pos in values and text.isalpha()  # object tiles require a data source below
            if text not in have and re.search(r"[A-Za-z]", text) and (status or not NOT_A_TITLE.search(text)):
                have.add(text)
                out.append({"file": rel, "line": t.count("\n", 0, pos) + 1, "name": text, "name_from": "label", "kind": drawn.get(pos, "tile"), "labels": [], "uses": [],
                            "span": [pos, min(end, len(t))], **({"value_span": values[pos]} if pos in values else {})})
        named = [x for x in out if x["name_from"] == "title"]
        # a file with titles: its titled blocks; else the one block named after it; its label tiles either way
        self._blocks[rel] = (named or [x for x in out if x["name_from"] == "file"][:1]) + [x for x in out if x["name_from"] == "label"]
        return self._blocks[rel]


def apply(m: Map, roots: dict[str, Path], depth: int = 8, only: str = "", flow_depth: int = 4) -> dict:
    """product.components for the pages of every repository whose root is given (`only`: a pattern on the route)."""
    pages = [e for e in m.of_type("entry") if e.get("kind") == "page"]
    all_pages = len(pages)
    if only:
        pages = [e for e in pages if re.search(only, e["id"])]
    calls: dict[str, list[dict]] = defaultdict(list)
    for l in m.links:
        if l["type"] == "calls":
            calls[l["from"]].append(l)
    repos: dict[str, _Repo] = {}
    multi = len(m.product.get("repos") or []) > 1

    def split(at: str, repo: str) -> str:
        rest = at.split(":", 1)[1] if multi and at.startswith(repo + ":") else at
        return rest.rsplit(":", 1)[0]
    walked: dict[str, tuple[list[str], dict[str, str]]] = {}      # page id -> files in reach order, file -> the file that imports it
    reach: dict[str, int] = defaultdict(int)
    todo_pages = []
    for p in pages:
        repo = p["id"].split(":", 1)[1].split("/", 1)[0]
        if repo not in roots:
            continue
        if repo not in repos:
            repos[repo] = _Repo(Path(roots[repo]))
        rp = repos[repo]
        start = split(p.get("at") or "", repo)
        if start not in rp._deps and not (rp.root / start).is_file():
            continue
        order, parent, queue = [start], {start: ""}, [(start, 0)]
        while queue:
            f, d = queue.pop(0)
            if d >= depth:
                continue
            for g in rp.deps(f):
                if g not in parent:
                    parent[g] = f
                    order.append(g)
                    queue.append((g, d + 1))
        walked[p["id"]] = (order, parent)
        for f in order:
            reach[(repo, f)] += 1
        todo_pages.append((p, repo, rp, start))
    out_pages = []
    stats = {"pages": all_pages, "pages_read": 0, "blocks": 0, "with_calls": 0, "handed": 0, "which": 0, "no_call": 0}
    n_pages = defaultdict(int)
    for _, repo, _, _ in todo_pages:
        n_pages[repo] += 1
    # a call that most pages of one section make (the section's shared scope or context) is not a block's data source by
    # itself: it is left out when a page's calls are counted and handed down
    sec_of = lambda p: (str((p.get("trigger") or {}).get("route") or "").strip("/").split("/") or [""])[0]      # noqa: E731
    sec_pages: dict[str, int] = defaultdict(int)
    sec_calls: dict[tuple, set] = defaultdict(set)
    starts = {p["id"]: rp.text(start) for p, _, rp, start in todo_pages}
    for p, _, _, _ in todo_pages:
        sec_pages[sec_of(p)] += 1
        for l in calls.get(p["id"], ()):
            sec_calls[(sec_of(p), l["to"])].add(p["id"])
    shared = {k for k, ps in sec_calls.items() if sec_pages[k[0]] >= 3 and len(ps) * 2 > sec_pages[k[0]]}
    for p, repo, rp, start in todo_pages:
        order, parent = walked[p["id"]]
        shell = {f for f in order if f != start and n_pages[repo] >= 10 and reach[(repo, f)] > SHELL_SHARE * n_pages[repo]}
        classes = {}                         # an Angular class name -> its file, for calls found through a method chain
        if any(l.get("via") for l in calls.get(p["id"], ())):
            for f in order:
                for c in rp.classes(f):
                    classes.setdefault(c, f)
        by_file: dict[str, list[dict]] = defaultdict(list)
        for l in calls.get(p["id"], ()):
            f = split(l["at"], repo)
            via = [str(v).split(".")[0] for v in l.get("via") or []]
            owner = next((classes[c] for c in via if c in classes and not INFRA.search(c)), None)
            if owner is None:
                owner = f
                while owner and not rp.visual(owner) and parent.get(owner):      # a hook file: the visual file that imports it
                    owner = parent[owner]
            by_file[owner if owner in parent else f].append(l)
        # Which call feeds which block (flow.py): a block gets the calls whose result it reads, by name, in its own file or
        # handed to it as a prop. Failing that: a file that holds one block and makes its own calls feeds that block; a page
        # with exactly one data call may hand it down (marked); otherwise nothing is given and the block says so.
        from .flow import Flow
        seeds: dict[str, dict[int, str]] = defaultdict(dict)
        for l in calls.get(p["id"], ()):
            f = split(l["at"], repo)
            if f not in shell:
                seeds[f][int(re.split(r"[:\-]", l["at"].rsplit(":", 1)[1])[0] or 0)] = l["to"]
        fl = Flow(rp.facts, [f for f in order if f not in shell], seeds, flow_depth)
        page_calls = [c for c in dict.fromkeys(c for d in seeds.values() for c in d.values()) if (sec_of(p), c) not in shared]
        blocks = []
        for f in order:
            if f in shell or not rp.visual(f):
                continue
            listed = [x for x in rp.blocks(f) if x["name_from"] != "label"]
            for b in rp.blocks(f):
                if b["name_from"] == "file" and f != start and (f in rp.absorbed or not by_file.get(f)):
                    continue        # no title and no call of its own: a building block, listed under what renders it
                b = dict(b)
                a_, b_ = b.pop("span", [0, 0])
                uses = b.pop("uses", [])
                got: list[str] = []
                fields: list[str] = []
                for g, x, y in [(f, *b.get("value_span", (a_, b_)))] + [(g, 0, len(rp.text(g))) for g in uses]:
                    c, fd = fl.of_span(rp.facts, g, x, y)
                    got += c
                    fields += fd
                la, lb = rp.text(f).count("\n", 0, a_) + 1, rp.text(f).count("\n", 0, b_) + 1
                got += [c for ln, c in seeds.get(f, {}).items() if la <= ln <= lb]       # a call made inside the block itself
                # the section's shared call (its scope or context) reaches most blocks by name: it is a block's source only
                # in the file that makes it; and a span that reads more calls than MAX_SOURCES is not one block's data
                got = [c for c in dict.fromkeys(got) if (sec_of(p), c) not in shared or c in seeds.get(f, {}).values()]
                if len(got) > MAX_SOURCES:
                    got = []
                named = set().union(*[v for g in [f] + uses for v in (fl.tracked.get(g) or {}).values()] or [set()])
                # its file's own calls, when their result could not be followed into a name (a followed one the block does not read is not its data)
                own = [l["to"] for g in [f] + uses for l in by_file.get(g, ()) if (sec_of(p), l["to"]) not in shared and l["to"] not in named]
                handed = False
                if not got and b["kind"] == "tile" and b["name_from"] == "label":
                    continue        # a label with a value that no data call is seen feeding: not listed as a tile
                if not got and own and len(listed) <= 1:
                    got = own
                elif not got and len(page_calls) == 1:
                    got, handed = page_calls, True
                got = list(dict.fromkeys(got))
                b["routes"] = [c for c in got if c.startswith("entry:")]
                b["outside"] = sum(1 for c in got if not c.startswith("entry:"))
                b["handed"] = handed
                if fields:
                    b["fields"] = list(dict.fromkeys(fields))[:6]
                if not got and page_calls:
                    b["which"] = len(page_calls)
                b["at"] = f"{repo + ':' if multi else ''}{f}:{b['line']}"
                b["lines"] = [la, lb]
                b["shows"] = uses
                if parent.get(f):
                    b["above"] = parent[f]
                blocks.append(b)
                stats["blocks"] += 1
                stats["handed" if handed else "with_calls" if got else "which" if page_calls else "no_call"] += 1
        inside = {g for b in blocks for g in b.pop("holds", ())}     # a component shown inside a titled block of this page is not listed again
        stats["blocks"] -= sum(1 for b in blocks if b["file"] in inside)
        blocks = [b for b in blocks if b["file"] not in inside]
        if any(b["file"] != start and b["name_from"] != "label" for b in blocks):        # the page's own file only wraps the blocks it renders
            stats["blocks"] -= sum(1 for b in blocks if b["file"] == start and b.get("wraps"))
            blocks = [b for b in blocks if not (b["file"] == start and b.get("wraps"))]
        last = {b["name"].lower(): k for k, b in enumerate(blocks)}        # a title twice on one page (a wrapper and what it renders): the deeper one
        stats["blocks"] -= len(blocks) - len(last)
        blocks = [b for k, b in enumerate(blocks) if last[b["name"].lower()] == k]
        route = str((p.get("trigger") or {}).get("route") or "")
        nav = rp.nav().get(route.rstrip("/") or "/")
        title = next((mm.group(2).strip() for mm in T_TEXT.finditer(rp.text(start)) if mm.group(1) == "h1"), "")
        site = {c: (f, ln) for f, d in seeds.items() for ln, c in d.items()}
        out_pages.append({"page": p["id"], "name": nav[0] if nav else title or route, "name_from": "nav" if nav else "title" if title else "route",
                          "repo": repo, "calls": [[c, site[c][0], site[c][1]] for c in page_calls[:16]],
                          **({"name_at": f"{repo + ':' if multi else ''}{nav[1]}"} if nav else {}), "blocks": blocks})
        stats["pages_read"] += 1
    # a block that sits on most pages of one section (a shared layout's part) is listed once, under the section's first page
    by_sec: dict[str, list[dict]] = defaultdict(list)
    for pg in out_pages:
        route = str((m.things.get(pg["page"], {}).get("trigger") or {}).get("route") or "")
        by_sec[(route.strip("/").split("/") or [""])[0]].append(pg)
    for pgs in by_sec.values():
        if len(pgs) < 3:
            continue
        seen: dict[tuple, int] = defaultdict(int)
        for pg in pgs:
            for b in pg["blocks"]:
                seen[(b["file"], b["line"])] += 1
        home = min(pgs, key=lambda pg: len(str((m.things.get(pg["page"], {}).get("trigger") or {}).get("route") or "")))
        # the section's layout (it holds the outlet) is around every page: the same component under the same name is its block
        layout = {(x["name"].lower(), g) for x in home["blocks"] for g in x["shows"]} if FRAME.search(starts.get(home["page"], "")) else set()
        for pg in pgs:
            if pg is not home:
                keep = [b for b in pg["blocks"] if (seen[(b["file"], b["line"])] * 2 <= len(pgs) or
                        not any(x["file"] == b["file"] and x["line"] == b["line"] for x in home["blocks"])) and
                        not any((b["name"].lower(), g) in layout for g in b["shows"])]
                stats["blocks"] -= len(pg["blocks"]) - len(keep)
                pg["blocks"] = keep
    for pg in out_pages:
        for b in pg["blocks"]:
            b.pop("shows", None)
            b.pop("wraps", None)
    m.product["components"] = {"pages": out_pages, "stats": stats}
    return stats
