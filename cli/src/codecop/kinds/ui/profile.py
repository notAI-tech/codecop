"""The product profile (docs/internal/frontend-part.md "Product profile and ranking", shape in its "Contracts"): what the
product is meant for, so the frontend checks that do not apply are not run (and coverage says why), inferred from the
repository's files without running anything.

Fields, each {value, source: inferred|user, confidence 0..1, signals: [{signal, path?, count?, detail}]}:
  mobile          never inferred as yes: phone width is checked only when a person sets mobile (the repository setting,
                  the profile answer or codecop.toml). The signals (the share of UI files with breakpoint classes or media
                  queries, a viewport meta, a PWA manifest or a native wrapper, mobile layout code, a desktop wrapper) are
                  recorded and shown; responsive code is common in desktop products, so they do not turn it on
  dark_mode       `dark:` classes outside a vendored UI kit, a theme toggle or theme library, dark colours in CSS
  languages       the locale codes found (locale files), with the i18n library
  rtl             a right-to-left locale, or right-to-left markup or styles
  keyboard_heavy  hotkey libraries, a command palette, the share of UI files with key handlers
  primary_widths  the widths the checks render at: desktop widths, plus a phone width when a person set mobile

A field with `source: user` in the stored profile (<out>/ui/profile.json, written by the runner from the hosted setting)
or set in `[kinds.ui] profile` of codecop.toml is kept as it is. A field inferred below `profile_ask_below` (0.6) is asked
once in the console and over MCP (mobile is never asked: it is off until set); until then the conservative default (no)
applies and the check is not run.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from .inventory import JS_EXT, JSX_IN_JS, SKIP_DIR, Source, skip_reason

SCHEMA_VERSION = 1
DIR = "ui"
FILE = "profile.json"
HIGH, MEDIUM, LOW = 0.9, 0.7, 0.4
SETTINGS = {"max_files": 20000, "max_file_bytes": 400_000, "desktop_widths": [1440, 1054], "phone_width": 390,
            "profile_ask_below": 0.6, "responsive_yes_share": 0.25, "responsive_no_share": 0.05, "dark_yes_share": 0.05, "keys_yes_share": 0.15}
FIELDS = ("mobile", "dark_mode", "languages", "rtl", "keyboard_heavy", "primary_widths")

BREAKPOINT = re.compile(r"(?<![\w-])(?:sm|md|lg|xl|2xl|max-sm|max-md|max-lg):[a-z!-]")
MEDIA = re.compile(r"@media[^{]*\((?:max|min)-width|useMediaQuery|matchMedia\(|useBreakpoint|useIsMobile|isMobile\b|"
                   r"breakpoints?\.(?:up|down|between)\(|\$(?:mobile|tablet|breakpoint)")
MOBILE_NAV = re.compile(r"\b(?:Mobile[A-Z]\w*|BottomNav\w*|BottomTab\w*|BottomSheet\w*|Hamburger\w*|useIsMobile|MenuToggle)\b"
                        r"|orientation:\s*portrait")    # a component made for phones (MobileNav, MobileFilterSheet), a portrait query
DARK_CLASS = re.compile(r"(?<![\w-])dark:[a-z!-]")
THEME_TOGGLE = re.compile(r"\b(?:ThemeToggle|ModeToggle|ThemeSwitch\w*|ColorModeSwitch\w*|DarkModeToggle|ThemeSelector|"
                          r"setTheme\(|toggleTheme\b|useColorMode\b|toggleColorMode\b|useDark\b|toggleDark\b|\b\w*[Tt]heme\w*\.toggle\(|"
                          r"\bisDark(?:Mode)?\b)")
DARK_CSS = re.compile(r"(?:\.dark\s*[{,]|\[data-theme=[\"']?dark|prefers-color-scheme:\s*dark|darkMode\s*:)")
KEY_HANDLER = re.compile(r"\b(?:onKeyDown|onKeyUp|@keydown|@keyup|on:keydown|onkeydown|addEventListener\(\s*[\"']key(?:down|up))")
VENDORED = re.compile(r"(^|/)components/ui/")
RTL = re.compile(r"""dir\s*=\s*[{"']*\s*["']?rtl|\brtl:[a-z]|\[dir=["']?rtl""")
RTL_LOCALES = {"ar", "he", "fa", "ur", "yi", "ps", "dv", "ckb", "iw", "sd", "ug"}
LOCALE = r"[a-z]{2,3}(?:[-_][A-Za-z]{2,4})?"
LOCALE_PATH = re.compile(rf"(?:^|/)(?:locales?|i18n|lang|langs|languages|messages|translations|intl|dictionaries)/(?:.*/)?({LOCALE})"
                         rf"(?:/|\.(?:json|ya?ml|po|ts|js|properties|ftl|xliff|arb)$)")
PKGS = {
    "native": ("@capacitor/core", "@capacitor/cli", "react-native", "expo", "@ionic/react", "@ionic/vue", "@ionic/angular",
               "@ionic/core", "nativescript", "@nativescript/core", "cordova"),
    "pwa": ("next-pwa", "@ducanh2912/next-pwa", "vite-plugin-pwa", "@vite-pwa/sveltekit", "@vite-pwa/nuxt", "workbox-webpack-plugin",
            "@serwist/next", "serwist"),
    "desktop": ("electron", "@tauri-apps/api", "@tauri-apps/cli", "@neutralinojs/lib", "@wailsio/runtime"),
    "theme": ("next-themes", "@vueuse/core", "mode-watcher", "use-dark-mode", "nuxt-color-mode", "@nuxtjs/color-mode", "theme-change"),
    "i18n": ("i18next", "react-i18next", "next-intl", "next-i18next", "vue-i18n", "@nuxtjs/i18n", "react-intl", "@lingui/core",
             "@lingui/react", "svelte-i18n", "@inlang/paraglide-js", "@inlang/paraglide-next", "typesafe-i18n", "rosetta",
             "@formatjs/intl", "i18n-js", "sveltekit-i18n", "@tolgee/react", "next-translate", "intl-messageformat"),
    "hotkeys": ("react-hotkeys-hook", "hotkeys-js", "mousetrap", "tinykeys", "@tanstack/react-hotkeys", "react-hotkeys",
                "@mantine/hooks", "kbar", "cmdk", "@react-aria/interactions", "vue-command-palette", "@vueuse/core"),
    "palette": ("cmdk", "kbar", "vue-command-palette", "react-cmdk"),
}


def _field(value, confidence: float, signals: list[dict], source: str = "inferred") -> dict:
    return {"value": value, "source": source, "confidence": round(float(confidence), 2), "signals": signals}


def _deps(source: Source) -> dict[str, str]:
    """{package name: the package.json that names it} over every package.json of the repository (not node_modules)."""
    out: dict[str, str] = {}
    for p in sorted(source.paths):
        if not p.endswith("package.json") or SKIP_DIR.search(p) or not (p == "package.json" or p.endswith("/package.json")):
            continue
        try:
            doc = json.loads((source.read(p) or b"{}").decode("utf8", "replace"))
        except ValueError:
            continue
        for key in ("dependencies", "devDependencies", "peerDependencies"):
            for name in (doc.get(key) or {}) if isinstance(doc, dict) else ():
                out.setdefault(name, p)
    return out


def _has(deps: dict, group: str) -> list[str]:
    return [n for n in PKGS[group] if n in deps]


VIEWPORT = re.compile(r"""<meta[^>]+name=["']viewport|export\s+const\s+viewport\b|\bviewport\s*:\s*[{"']""")


def _in(text: str, rx: re.Pattern, *words: str):
    """`rx.search(text)`, asked only of a text that holds one of `words`: the plain text every match of `rx` has one of.
    Finding a word is far cheaper than the pattern, and most files hold none."""
    return any(w in text for w in words) and rx.search(text)


def gather(source: Source) -> dict:
    """The raw counts the verdicts rest on (kept in the profile file, so a person can check them)."""
    deps = _deps(source)
    ui, css, s = [], [], {"files": 0, "responsive": 0, "dark_files": 0, "dark_vendored": 0, "key_files": 0, "toggle": [],
                         "mobile_nav": [], "dark_css": [], "rtl": [], "viewport": [], "manifest": [], "locales": set(),
                         "native_config": []}
    for p in sorted(source.paths):
        low = p.lower()
        if SKIP_DIR.search(p):
            if re.search(r"(^|/)(public|static)/[^/]*manifest[^/]*\.(json|webmanifest)$", low):
                s["manifest"].append(p)
            continue
        m = LOCALE_PATH.search(p)
        if m and not skip_reason(p) == "tests":
            s["locales"].add(m.group(1).replace("_", "-"))
        if re.search(r"(^|/)(capacitor\.config\.(ts|js|json)|ionic\.config\.json)$", low):
            s["native_config"].append(p)
        if re.search(r"(manifest\.json|\.webmanifest)$", low) and "node_modules" not in low:
            s["manifest"].append(p)
        if skip_reason(p) is None:
            ui.append(p)
        elif low.endswith((".css", ".scss", ".sass", ".less", ".styl", ".html", ".pcss")) or re.search(
                r"(^|/)(tailwind\.config|nuxt\.config|app\.config|uno\.config)\.(t|j|mj|cj)s$|(^|/)layout\.(t|j)sx?$", low):
            css.append(p)
    ui_set = set(ui)
    for p in (ui + css)[: SETTINGS["max_files"]]:
        raw = source.read(p)
        if not raw or len(raw) > SETTINGS["max_file_bytes"]:
            continue
        t = raw.decode("utf8", "replace")
        if p in ui_set and p.endswith(JS_EXT) and not JSX_IN_JS.search(t):
            continue        # plain JavaScript: not a UI file
        if p in ui_set:
            s["files"] += 1
            if _in(t, BREAKPOINT, "sm:", "md:", "lg:", "xl:") or MEDIA.search(t):
                s["responsive"] += 1
            if _in(t, DARK_CLASS, "dark:"):
                if VENDORED.search(p):
                    s["dark_vendored"] += 1
                else:
                    s["dark_files"] += 1
            if _in(t, KEY_HANDLER, "key", "Key"):
                s["key_files"] += 1
            vendored = bool(VENDORED.search(p))     # a UI kit copied in (shadcn): it carries dark: classes and mobile
            if len(s["toggle"]) < 5 and not vendored and _in(t, THEME_TOGGLE, "Theme", "theme", "Mode", "Dark"):     # code whether the product uses them
                s["toggle"].append(p)
            if len(s["mobile_nav"]) < 5 and not vendored and _in(t, MOBILE_NAV, "Mobile", "Bottom", "Hamburger", "MenuToggle", "orientation:"):
                s["mobile_nav"].append(p)
        if len(s["dark_css"]) < 5 and DARK_CSS.search(t):
            s["dark_css"].append(p)
        if len(s["rtl"]) < 5 and _in(t, RTL, "rtl"):
            s["rtl"].append(p)
        if len(s["viewport"]) < 3 and _in(t, VIEWPORT, "viewport"):
            s["viewport"].append(p)
        if p not in ui_set and re.search(r"@media[^{]*\((?:max|min)-width", t):
            s.setdefault("css_media", []).append(p)
    s["locales"] = sorted(s["locales"])
    s["deps"] = {g: _has(deps, g) for g in PKGS}
    s["manifest_standalone"] = []
    for p in s["manifest"][:5]:
        raw = source.read(p) or b""
        if re.search(rb'"display"\s*:\s*"(standalone|fullscreen|minimal-ui)"', raw):
            s["manifest_standalone"].append(p)
    return s


def _share(n: int, d: int) -> float:
    return n / d if d else 0.0


def S(code: str, detail: str, path: str = "", count: int | None = None) -> dict:
    """One signal (the shared contract): {signal, path?, count?, detail <= 120 characters}."""
    out: dict = {"signal": code, "detail": detail[:120]}
    if path:
        out["path"] = path
    if count is not None:
        out["count"] = int(count)
    return out


def infer(s: dict) -> dict:
    files = s["files"]
    out: dict = {}
    # mobile
    resp = _share(s["responsive"], files)
    sig = [S("responsive_classes", f"{s['responsive']} of {files} UI files use breakpoints or media queries ({resp:.0%})", count=s["responsive"])]
    native, pwa, desk = s["deps"]["native"] + s["native_config"], s["deps"]["pwa"] + s["manifest_standalone"], s["deps"]["desktop"]
    css_media = s.get("css_media") or []
    if css_media:
        sig.append(S("media_queries", f"{len(css_media)} stylesheets with width media queries", css_media[0], len(css_media)))
        resp = max(resp, SETTINGS["responsive_yes_share"]) if len(css_media) >= 3 else resp
    if native:
        sig.append(S("capacitor", "native wrapper: " + ", ".join(native[:3])))
    if pwa:
        sig.append(S("pwa_manifest", "PWA: " + ", ".join(pwa[:2])))
    if s["mobile_nav"]:
        sig.append(S("mobile_nav", "mobile layout code", s["mobile_nav"][0], len(s["mobile_nav"])))
    if s["viewport"]:
        sig.append(S("viewport_meta", "viewport meta", s["viewport"][0]))
    if desk:
        sig.append(S("desktop_wrapper", "desktop wrapper: " + ", ".join(desk[:2])))
    yes, no = SETTINGS["responsive_yes_share"], SETTINGS["responsive_no_share"]
    if native or (pwa and (s["mobile_nav"] or resp >= yes)) or (s["mobile_nav"] and resp >= yes):
        looks = "the signals suggest a mobile product (strong)"
    elif s["mobile_nav"] or pwa or resp >= yes:
        looks = "the signals suggest a mobile product"
    elif (desk or files) and resp < no:
        looks = "the signals suggest a desktop product"
    else:
        looks = "the signals do not decide"
    # never yes by inference (owner): responsive code is common in desktop products; a person turns phone width on
    out["mobile"] = _field(False, HIGH, [S("off_unless_set", f"off until mobile is set; {looks}")] + sig)
    # dark mode
    dshare = _share(s["dark_files"], files)
    sig = [S("dark_classes", f"{s['dark_files']} of {files} UI files use dark: classes ({dshare:.0%})"
             + (f", {s['dark_vendored']} more in a vendored UI kit" if s["dark_vendored"] else ""), count=s["dark_files"])]
    lib = [t for t in s["deps"]["theme"] if t != "@vueuse/core"]
    if s["toggle"]:
        sig.append(S("theme_toggle", "theme toggle", s["toggle"][0], len(s["toggle"])))
    if lib:
        sig.append(S("theme_library", "theme library: " + ", ".join(lib)))
    if s["dark_css"]:
        sig.append(S("dark_css", "dark colours in CSS", s["dark_css"][0], len(s["dark_css"])))
    if s["toggle"] and (dshare >= SETTINGS["dark_yes_share"] or s["dark_css"] or lib):
        out["dark_mode"] = _field(True, HIGH, sig)
    elif s["toggle"] or lib or dshare >= SETTINGS["dark_yes_share"]:
        out["dark_mode"] = _field(True, MEDIUM, sig)
    elif not s["dark_files"] and not s["dark_css"] and not s["dark_vendored"]:
        out["dark_mode"] = _field(False, MEDIUM if files else LOW, sig)
    else:
        out["dark_mode"] = _field(bool(s["dark_files"] or s["dark_css"]), LOW, sig)
    # languages and right-to-left
    i18n, locales = s["deps"]["i18n"], s["locales"]
    rtl_loc = [x for x in locales if x.split("-")[0].lower() in RTL_LOCALES]
    sig = ([S("i18n_library", "i18n: " + ", ".join(i18n[:3]))] if i18n else []) \
        + ([S("locale_files", f"{len(locales)} locales: " + ", ".join(locales[:8]), count=len(locales))] if locales else [])
    if i18n and len(locales) >= 2:
        out["languages"] = _field(locales, HIGH, sig)
    elif i18n or len(locales) >= 2:
        out["languages"] = _field(locales, MEDIUM, sig)
    else:
        out["languages"] = _field(locales, MEDIUM if files else LOW, sig or [S("i18n_library", "no i18n library, no locale files")])
    rsig = ([S("rtl_locale", "right-to-left locales: " + ", ".join(rtl_loc))] if rtl_loc else []) \
        + ([S("rtl_markup", "rtl markup or styles", s["rtl"][0], len(s["rtl"]))] if s["rtl"] else [])
    if rtl_loc:
        out["rtl"] = _field(True, HIGH, rsig)
    elif s["rtl"]:
        out["rtl"] = _field(True, MEDIUM if (i18n or locales) else LOW, rsig)
    else:
        out["rtl"] = _field(False, MEDIUM if files else LOW, [S("rtl_locale", "no right-to-left locale or markup")])
    # keyboard-heavy
    kshare = _share(s["key_files"], files)
    hk = [x for x in s["deps"]["hotkeys"] if x not in ("@mantine/hooks", "@vueuse/core", "@react-aria/interactions") and x not in PKGS["palette"]]
    palette = s["deps"]["palette"]
    sig = [S("key_handlers", f"{s['key_files']} of {files} UI files handle keys ({kshare:.0%})", count=s["key_files"])]
    if hk:
        sig.append(S("hotkeys", "hotkeys: " + ", ".join(hk)))
    if palette:
        sig.append(S("command_palette", "command palette: " + ", ".join(palette)))
    if hk and (palette or kshare >= SETTINGS["keys_yes_share"]):
        out["keyboard_heavy"] = _field(True, HIGH, sig)
    elif hk or kshare >= SETTINGS["keys_yes_share"]:
        out["keyboard_heavy"] = _field(True, MEDIUM, sig)
    elif palette:       # a command menu alone: UI kits pull it in for a combobox
        out["keyboard_heavy"] = _field(True, LOW, sig)
    else:
        out["keyboard_heavy"] = _field(False, MEDIUM if files else LOW, sig)
    out["primary_widths"] = widths(out["mobile"])
    return out


def ask_below(settings: dict | None = None) -> float:
    try:
        return float((settings or {}).get("profile_ask_below", SETTINGS["profile_ask_below"]))
    except (TypeError, ValueError):
        return SETTINGS["profile_ask_below"]


def sure(f: dict | None, threshold: float = SETTINGS["profile_ask_below"]) -> bool:
    """A field the checks may act on: set by the user, or inferred at the threshold or above."""
    return bool(f) and (f.get("source") == "user" or float(f.get("confidence") or 0) >= threshold)


def phone_on(mobile: dict | None) -> bool:
    """Phone width is checked only when a person set mobile to yes (source user); an inferred value never turns it on."""
    return bool(mobile) and mobile.get("source") == "user" and bool(mobile.get("value"))


def widths(mobile: dict, threshold: float = SETTINGS["profile_ask_below"]) -> dict:
    w = list(SETTINGS["desktop_widths"])
    on = phone_on(mobile)
    return _field(w + [SETTINGS["phone_width"]] if on else w, float(mobile.get("confidence") or LOW),
                  [S("from_mobile", "desktop widths" + (", a phone width (a mobile product)" if on else ""))],
                  "user" if mobile.get("source") == "user" else "inferred")


def merge(inferred: dict, stored: dict | None) -> dict:
    """Fields with `source: user` in the stored profile (the runner writes the hosted one to <out>/ui/profile.json, or
    `[kinds.ui] profile` in codecop.toml gives plain values) are kept as they are; the rest is inferred."""
    out = dict(inferred)
    for k, v in ((stored or {}).get("fields") or {}).items() if isinstance((stored or {}).get("fields"), dict) else ():
        if k in FIELDS and isinstance(v, dict) and v.get("source") == "user":
            out[k] = {**v, "confidence": 1.0}
    for k, v in ((stored or {}).get("plain") or {}).items():
        if k in FIELDS and v is not None:
            out[k] = _field(list(v) if isinstance(v, (list, tuple)) else v, 1.0, [S("user", "confirmed by user")], "user")
    if out.get("mobile", {}).get("source") == "user" and out.get("primary_widths", {}).get("source") != "user":
        out["primary_widths"] = widths(out["mobile"])
    return out


CHECKS = {   # check: (field, what the check is in words, why it does not apply in words)
    "narrow_widths": ("mobile", "phone width", "not a mobile product"),
    "dark_mode": ("dark_mode", "dark mode", "no dark mode"),
    "rtl": ("rtl", "right-to-left layout", "no right-to-left language"),
    "long_text": ("languages", "long translated text", "one language"),
    "keyboard_shortcuts": ("keyboard_heavy", "keyboard shortcuts", "not keyboard-heavy"),
}


def checks(fields: dict, threshold: float = SETTINGS["profile_ask_below"]) -> dict:
    """{check: {run, what, why, reason}}. A check runs when its field is yes and sure (`sure`); unsure, the conservative
    default (no) applies until the user answers, and the words say so. Not run: reason `ui.not_applicable_by_profile`."""
    out = {}
    for name, (field, words, no) in CHECKS.items():
        f = fields.get(field) or {}
        on = len(f.get("value") or []) >= 2 if name == "long_text" else bool(f.get("value"))
        sigs = [x.get("detail") for x in f.get("signals") or [] if isinstance(x, dict)]
        by = "confirmed by user" if f.get("source") == "user" else "inferred from " + (sigs[0] if sigs else "nothing")
        if name == "narrow_widths" and not (f.get("source") == "user"):
            out[name] = {"run": False, "what": words, "why": "off unless mobile is set in the repository settings or codecop.toml",
                         "reason": "ui.not_applicable_by_profile"}
        elif on and sure(f, threshold):
            out[name] = {"run": True, "what": words, "why": by}
        elif on:
            out[name] = {"run": False, "what": words, "why": f"not sure, asks the user: {by}", "reason": "ui.not_applicable_by_profile"}
        else:
            out[name] = {"run": False, "what": words, "why": f"{no}: {by}", "reason": "ui.not_applicable_by_profile"}
    return out


def build(root: Path | str, stored: dict | None = None, source: Source | None = None, settings: dict | None = None) -> dict:
    """The profile: inferred from the repository, with the user's fields from `stored` kept."""
    src = source or Source(root)
    s = gather(src)
    fields = merge(infer(s), stored)
    th = ask_below(settings)
    return {"schema_version": SCHEMA_VERSION, "fields": fields, "checks": checks(fields, th),
            "ask": [k for k, f in fields.items() if k not in ("primary_widths", "mobile") and not sure(f, th)],
            "counts": {k: v for k, v in s.items() if k in ("files", "responsive", "dark_files", "dark_vendored", "key_files")}}


def read(out_dir: Path | str) -> dict | None:
    try:
        doc = json.loads((Path(out_dir) / DIR / FILE).read_text())
    except (OSError, ValueError):
        return None
    return doc if isinstance(doc, dict) else None


def write(out_dir: Path | str, profile: dict) -> Path:
    p = Path(out_dir) / DIR / FILE
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(profile, indent=1, ensure_ascii=False))
    return p


def not_run_lines(profile: dict) -> list[str]:
    """`not run: narrow widths (not a mobile product: inferred from ...)` per check that did not run."""
    return [f"not run: {c['what']} ({c['why']})" for c in (profile.get("checks") or {}).values() if not c.get("run")]


def not_run_short(profile: dict) -> str:
    """One clause for the end of a scan: `not run: narrow widths (not a mobile product), dark mode (not sure, asks the
    user)`; the signals are in not_run_lines and profile.json."""
    got = [f"{c['what']} ({c['why'].split(':')[0]})" for c in (profile.get("checks") or {}).values() if not c.get("run")]
    return "not run: " + ", ".join(got) if got else ""
