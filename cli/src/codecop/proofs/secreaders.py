"""Two safety-net readers on a change's own added lines, for the security record (exceptions.py). Not a scanner: each
reads only explicit, literal shapes, and a hit is one Question row ("Security exception") only while no exception note
covers its line. The row closes by the note (Claimed while an agent recorded it, Approved once a person confirmed it) or
by the line going away.

  verify_off   TLS, certificate, signature or token verification explicitly turned off with a literal:
               Go `InsecureSkipVerify: true`; Python `ssl.CERT_NONE`, `check_hostname = False`,
               `_create_unverified_context()`, `verify=False`, PyJWT `"verify_signature": False` / `"verify_exp": False`,
               `algorithms=["none"]`; Node `rejectUnauthorized: false`, `NODE_TLS_REJECT_UNAUTHORIZED = "0"`,
               jsonwebtoken `ignoreExpiration: true`; Rust `danger_accept_invalid_certs(true)` / `_hostnames(true)`;
               Java `NoopHostnameVerifier`, `InsecureTrustManagerFactory`; .NET `DangerousAcceptAnyServerCertificateValidator`.
  auth_off     sign-in explicitly turned off on one route by the opt-out its framework provides (where the default is
               sign-in on): django-ninja `auth=None` in a route decorator; Django REST framework `permission_classes =
               [AllowAny]`, `@permission_classes([AllowAny])`, `authentication_classes = []`; Django
               `@login_not_required`; NestJS `@Public()`, `@SkipAuth()`, `@AllowAnonymous()`; ASP.NET `[AllowAnonymous]`;
               Spring `.requestMatchers("/x").permitAll()`; Rails `skip_before_action :authenticate_user!`; Laravel
               `->withoutMiddleware('auth')`; `skip_auth=True` in a route decorator.

Left out: tests, examples, docs, scripts, CLI code, CI and local-development files; comments, docstrings and text inside
strings; a value read from a setting, or a literal on a branch over a setting or option word (insecure, skip, verify,
ssl, tls, allow, config, env, debug, dev, local) in the three lines above; routes that are public by design (their path,
function or class names login, signup, register, logout, password reset, health, a webhook, an OAuth callback, a token,
an invite, a share link, docs, public: PUBLIC_WORDS); base classes and mixins. Each reader is a setting: [prove] security_verify_off,
security_auth_off (true).
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

from . import rules

READERS = ("verify_off", "auth_off")
SETTINGS = {"verify_off": "security_verify_off", "auth_off": "security_auth_off"}
EXTS = (".py", ".go", ".rs", ".ts", ".tsx", ".js", ".mjs", ".cjs", ".mts", ".cts", ".java", ".kt", ".cs", ".rb", ".php")
SCORE = 9

# paths never read: tests, examples, docs, scripts, CLI code, CI, local development, vendored or generated code
NOT_HERE = re.compile(
    r"(^|/)(tests?|__tests__|__mocks__|spec|specs|e2e|cypress|testdata|test_?data|fixtures?|mocks?|examples?|samples?|demos?|docs?|"
    r"scripts?|bin|tools|benchmarks?|bench|playground|stories|cli|\.github|\.circleci|\.gitlab|ci|\.devcontainer|dev|devtools|local|"
    r"vendor|node_modules|third_party|generated|migrations|e2e[-_]?tests?|playwright|integration[-_]?tests?)(/|$)|"
    r"(^|/)codegen[^/]*$|@\d[\w.-]*\.[cm]?js$|(^|/)(public|static|assets|www)/.*\.[cm]?js$|"
    r"(_test\.go|\.test\.[cm]?[jt]sx?|\.spec\.[cm]?[jt]sx?|_spec\.rb|(^|/)test_[^/]*\.py|_tests?\.py|(^|/)conftest\.py|Tests?\.(java|kt|cs)|"
    r"\.stories\.[jt]sx?|\.d\.ts|\.min\.js|_pb2\.py|\.pb\.go)$|"
    r"(^|/)(docker-)?compose[^/]*$|(^|/)\.env|(^|/)(local|dev|devel|development|debug)([._-][^/]*)?\.\w+$|(^|/)settings/(dev|local|test)\w*\.py$|"
    r"[._-](local|dev|devel|development|test)\.\w+$", re.I)

COMMENT = re.compile(r"^\s*(#|//|/\*|\*|--|<!--|'''|\"\"\")")
# a branch over a setting or an option word: the literal is somebody's choice, behind a switch
BRANCH = re.compile(r"\b(if|elif|else|when|unless|case|switch|match)\b|\?|&&|\|\|")
OPTION = re.compile(r"insecure|skip|verif|ssl|tls|allow|config|settings|env", re.I)

TLS = [
    re.compile(r"\bInsecureSkipVerify\s*:\s*true\b"),
    re.compile(r"\bCERT_NONE\b"),
    re.compile(r"\bcheck_hostname\s*=\s*False\b"),
    re.compile(r"\b_create_unverified_context\s*\("),
    re.compile(r"\brejectUnauthorized\s*:\s*false\b"),
    re.compile(r"\bNODE_TLS_REJECT_UNAUTHORIZED\b\s*\]?\s*=\s*[\"'`]?0"),
    re.compile(r"\bdanger_accept_invalid_(?:certs|hostnames)\s*\(\s*true\s*\)"),
    re.compile(r"\bNoopHostnameVerifier\b|\bInsecureTrustManagerFactory\b|\bALLOW_ALL_HOSTNAME_VERIFIER\b"),
    re.compile(r"\bDangerousAcceptAnyServerCertificateValidator\b"),
    re.compile(r"(?<![\w.])verify\s*=\s*False\b"),
]
TOKEN = [
    re.compile(r"[\"']verify_signature[\"']\s*:\s*False\b"),
    re.compile(r"\bverify_signature\s*=\s*False\b"),
    re.compile(r"\bignoreExpiration\s*:\s*true\b"),
    re.compile(r"\balgorithms\s*=\s*\[\s*[\"']none[\"']", re.I),
]
JWT = re.compile(r"\bjwt\b|\bjose\b|token", re.I)

ROUTE_DECOR = re.compile(r"^\s*@\s*[\w.]+\.(get|post|put|patch|delete|head|options|api_operation|api_route|route|websocket)\s*\(", re.I)
AUTH = [  # (pattern, form): "decorator" needs a route decorator around it, "class" is a view's attribute
    (re.compile(r"(?<![\w.])auth\s*=\s*None\b"), "decorator"),
    (re.compile(r"(?<![\w.])skip_auth\s*=\s*True\b"), "decorator"),
    (re.compile(r"^\s*permission_classes\s*(?::[^=]+)?=\s*[\[(]\s*(?:[\w.]+\.)?AllowAny\s*,?\s*[\])]"), "class"),
    (re.compile(r"^\s*authentication_classes\s*(?::[^=]+)?=\s*(?:\[\s*\]|\(\s*\))"), "class"),
    (re.compile(r"^\s*@permission_classes\s*\(\s*[\[(]\s*(?:[\w.]+\.)?AllowAny\s*,?\s*[\])]\s*\)"), "function"),
    (re.compile(r"^\s*@login_not_required\b"), "function"),
    (re.compile(r"^\s*@(?:Public|SkipAuth|AllowAnonymous|IsPublic)\s*\(\s*\)"), "function"),
    (re.compile(r"^\s*\[\s*AllowAnonymous\s*\]"), "function"),
    (re.compile(r"\.(?:requestMatchers|antMatchers|mvcMatchers|regexMatchers)\s*\(([^)]*)\)\s*\.permitAll\s*\(\s*\)"), "matcher"),
    (re.compile(r"^\s*skip_before_action\s+:(?:authenticate\w*!?|require_login|require_user|authorize\w*!?|ensure_\w*signed_in\w*)"), "rails"),
    (re.compile(r"->withoutMiddleware\s*\(\s*\[?\s*[\"']auth"), "matcher"),
]
# routes, functions and classes that are public by design: a word of their path or name (`sign_in`, `SignInView` and
# `/auth/signin` all read `signin`)
PUBLIC_WORDS = frozenset((
    "login logout signin signout signup register registration webhook webhooks hook hooks health healthz healthcheck ready readyz "
    "readiness liveness live livez ping callback callbacks oauth oauth2 oidc saml sso token tokens password passwords reset forgot "
    "verify verification invite invites invitation share shared sharing public docs openapi swagger robots favicon wellknown "
    "anonymous guest captcha csrf unsubscribe otp 2fa mfa twofactor passkey passkeys webauthn magiclink notfound").split())
# a view with its own authentication class; a route that checks a signature itself (a webhook); a comment that says the
# route is public on purpose
OWN_AUTH = re.compile(r"\s*authentication_classes\s*(?::[^=]+)?=\s*[\[(]\s*($|[\w.]+)")
EMPTY = re.compile(r"=\s*(\[\s*\]|\(\s*\))")
SIGNED = re.compile(r"signature|hmac|compare_digest|verify_?webhook|X-Hub-Signature|Stripe-Signature|X-Slack-Signature", re.I)
SAID_PUBLIC = re.compile(r"(#|//|/\*|\*|\"\"\")\s*.*\b(public|no auth|unauthenticated|anonymous|without (sign|log)ging in)\b", re.I)
# an enclosing name that says the check is off by choice (a flag, an option): `skipTlsVerification`, `insecure`
NAMED_OPTION = re.compile(r"insecure|skip_?(?:tls|ssl|cert|verif)|allow_?(?:insecure|self_?signed|invalid)|no_?verify", re.I)
# a token read without its signature on purpose, before it is verified: `unverified = jwt.decode(...)`
AUTH_IN_BODY = re.compile(r"HTTP_AUTHORIZATION|headers\.get\(\s*[\"']Authorization|_?authenticate\w*\(|authenticates_in_handler")
UNVERIFIED = re.compile(r"unverified|unvalidated|untrusted|\bpeek", re.I)
BASE_CLASS = re.compile(r"Base|Mixin|Abstract|^_")
DEF = re.compile(r"^\s*(?:(?:async\s+)?def|(?:public|private|protected|internal|static|async|export|override|virtual|\s)*"
                 r"(?:function\s+|fun\s+)?(?:[\w<>\[\],.?]+\s+)?)\s*(\w+)\s*\(")
CLASS = re.compile(r"^(\s*)(?:export\s+)?(?:public\s+|abstract\s+)*class\s+(\w+)")
STRING = re.compile(r"\"(?:[^\"\\\n]|\\.)*\"|'(?:[^'\\\n]|\\.)*'|`(?:[^`\\\n]|\\.)*`")

WHY = "A check turned off on purpose and recorded nowhere is how it lives on for years; written down, reviewers and the next agent see it."
COST = "about 1 minute: say why it is on purpose, or turn the check back on"


def on(st: dict, reader: str) -> bool:
    return bool(st.get(SETTINGS[reader], True))


def readable(path: str) -> bool:
    return path.endswith(EXTS) and not NOT_HERE.search(path)


def _docstrings(lines: list[str]) -> set[int]:
    """The line numbers inside triple-quoted strings (Python docstrings and the like), 1-based."""
    inside, out, quote = False, set(), ""
    for i, t in enumerate(lines, 1):
        n = 0
        for q in ('"""', "'''"):
            if q in t and (not inside or q == quote):
                n = t.count(q)
                if not inside and n % 2 == 1:
                    inside, quote = True, q
                    out.add(i)
                    break
                if inside and n % 2 == 1:
                    inside = False
                    out.add(i)
                    break
                if n:
                    out.add(i)          # opened and closed on the line
                    break
        else:
            if inside:
                out.add(i)
    return out


def _in_string(text: str, start: int, end: int) -> bool:
    """Whether text[start:end] lies inside one string literal (a rule's pattern, a message), not code."""
    return any(m.start() < start and end <= m.end() and not (m.start() == start or m.end() == end) for m in STRING.finditer(text))


def _behind_option(lines: list[str], n: int, most: int = 6, window: int = 12) -> bool:
    """A literal on a branch over a setting or an option word: the line itself (a ternary), or one of the `most` blocks it
    sits in (the less-indented lines above it, within `window` lines: an `if`, a `case`, a ternary's branch, a call's
    opening line), the option word on the branch's line or the two lines above it (a condition split over lines); or a
    block whose name says the check is off by choice (`skipTlsVerification`, `insecure`)."""
    def branch(i: int) -> bool:
        u = lines[i - 1]
        if not BRANCH.search(u):
            return False
        cont = bool(re.match(r"\s*(\?|:|&&|\|\||and\b|or\b)", u))      # the condition is on the lines above
        return any(OPTION.search(lines[j - 1]) for j in range(max(1, i - 2) if cont else i, i + 1))
    if branch(n):
        return True
    t = lines[n - 1]
    ind, seen = len(t) - len(t.lstrip()), 0
    for i in range(n - 1, max(0, n - 7), -1):      # a guard just above: `if not settings.x: return ...`, then the line
        u = lines[i - 1]
        if u.strip() and len(u) - len(u.lstrip()) <= ind and branch(i) and any(re.match(r"\s*return\b", lines[j - 1]) for j in range(i + 1, min(n, i + 3))):
            return True
    for i in range(n - 1, max(0, n - 1 - window), -1):
        u = lines[i - 1]
        if not u.strip() or COMMENT.match(u):
            continue
        k = len(u) - len(u.lstrip())
        if k < ind:
            if branch(i) or NAMED_OPTION.search(u):
                return True
            ind, seen = k, seen + 1
            if seen >= most:
                break
    return False


def _name_below(lines: list[str], n: int, most: int = 14) -> str:
    """The name of the function or method the decorators from line n decorate (their continuation lines skipped)."""
    for i in range(n, min(len(lines), n + most)):
        t = lines[i]
        if t.strip().startswith(("@", "[", "#[")) or not t.strip():
            continue
        m = DEF.match(t)
        if m and not re.match(r"\s*[\w.]+\s*=", t):
            return m.group(1)
    return ""


def _class_above(lines: list[str], n: int) -> str:
    ind = len(lines[n - 1]) - len(lines[n - 1].lstrip())
    for i in range(n - 1, 0, -1):
        m = CLASS.match(lines[i - 1])
        if m and len(m.group(1)) < ind:
            return m.group(2)
    return ""


def _decorator_block(lines: list[str], n: int) -> tuple[int, int]:
    """(first, last) lines of the decorators around line n: up over decorator lines and their continuations, down to the
    def/method line."""
    first = n
    for i in range(n, max(0, n - 8), -1):
        t = lines[i - 1].strip()
        if t.startswith(("@", "[")):
            first = i
        elif i != n and (t.endswith((",", "(")) or t.startswith((")", "]")) or "=" in t and not DEF.match(lines[i - 1])):
            continue
        elif i != n:
            break
    last = n
    for i in range(n, min(len(lines), n + 12) + 1):
        if DEF.match(lines[i - 1]) and not lines[i - 1].strip().startswith(("@", "[")):
            last = i
            break
    return first, last


WRITE_WORDS = re.compile(r"[\"'](POST|PUT|PATCH|DELETE)[\"']|\b(Http)?(Post|Put|Patch|Delete)\b|HttpMethod\.(POST|PUT|PATCH|DELETE)|"
                         r"Route::(post|put|patch|delete|match|any)\b", re.I)
READ_ONLY = re.compile(r"[\"'](GET|HEAD|OPTIONS)[\"']|\b(Http)?(Get|Head|Options)\b|HttpMethod\.(GET|HEAD|OPTIONS)|Route::(get|view)\b", re.I)
WRITE_DEF = re.compile(r"^\s*(async\s+)?def\s+(post|put|patch|delete|create|update|partial_update|destroy|perform_\w+)\s*\(|"
                       r"\b(Create|Update|Destroy)ModelMixin\b|\bModelViewSet\b|\b(Create|Update|Destroy|ListCreate|RetrieveUpdate\w*)APIView\b")


def _writes(lines: list[str], n: int, form: str, t: str, m: re.Match) -> bool:
    """Whether the route the opt-out is on can write: its method (a decorator's, a DRF view's handlers, Rails `only:`), or
    not known (then yes)."""
    if form == "decorator":
        first, last = _decorator_block(lines, n)
        block = " ".join(lines[first - 1:last])
        d = next((ROUTE_DECOR.match(x) for x in lines[first - 1:last] if ROUTE_DECOR.match(x)), None)
        verb = d.group(1).lower() if d else ""
        if verb in ("post", "put", "patch", "delete"):
            return True
        if verb in ("get", "head", "options"):
            return False
        return not READ_ONLY.search(block) or bool(WRITE_WORDS.search(block))
    if form == "function" or (form == "class" and t.rstrip().endswith(",")):
        first, last = _decorator_block(lines, n)
        block = " ".join(lines[first - 1:last])
        if form == "class":     # `@action(...)`: GET unless its methods say otherwise
            return bool(WRITE_WORDS.search(block))
        if WRITE_WORDS.search(block):
            return True
        return not READ_ONLY.search(block)
    if form == "class":
        start = next((i for i in range(n, 0, -1) if CLASS.match(lines[i - 1])), n)
        ind = len(lines[start - 1]) - len(lines[start - 1].lstrip())
        body = [lines[start - 1]]
        for x in lines[start:]:
            if x.strip() and len(x) - len(x.lstrip()) <= ind:
                break
            body.append(x)
        return any(WRITE_DEF.search(x) for x in body)
    if form == "rails":
        only = t[m.end():]
        return bool(re.search(r":(create|update|destroy|new|edit|\w*import\w*|\w*delete\w*)\b", only)) or not re.search(r":(index|show)\b", only)
    if form == "matcher":
        return not READ_ONLY.search(t) or bool(WRITE_WORDS.search(t))
    return True


def _said_public(lines: list[str], n: int) -> bool:
    """A comment in the three lines above (or on the line) that says the route is public on purpose."""
    return any(SAID_PUBLIC.search(lines[i - 1]) for i in range(max(1, n - 3), n + 1))


def _public(*names: str) -> bool:
    for x in names:
        x = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1_\2", str(x or ""))       # CSRFToken -> CSRF_Token
        words = re.findall(r"[a-z0-9]+", re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", x).lower())
        if any(w in PUBLIC_WORDS for w in words) or any(a + b in PUBLIC_WORDS for a, b in zip(words, words[1:])):
            return True
    return False


def _auth_hit(path: str, lines: list[str], n: int, pat: re.Pattern, form: str) -> dict | None:
    t = lines[n - 1]
    m = pat.search(t)
    if not m or _in_string(t, m.start(), m.end()):
        return None
    name = cls = ""
    route_text = ""
    if form == "decorator":
        first, last = _decorator_block(lines, n)
        block = lines[first - 1:last]
        if not any(ROUTE_DECOR.match(x) for x in block):
            return None             # `auth=None` of an HTTP client or a helper, not a route
        name = _name_below(lines, first)
        route_text = " ".join(" ".join(m2.group(0) for m2 in STRING.finditer(x)) for x in block if x.strip().startswith("@"))
        cls = _class_above(lines, first) if lines[first - 1][:1].isspace() else ""
    elif form == "class" and t.rstrip().endswith(","):
        # a keyword of a decorator call (`@action(..., permission_classes=[AllowAny])`): the method it decorates
        first, last = _decorator_block(lines, n)
        name = _name_below(lines, first)
        route_text = " ".join(" ".join(m2.group(0) for m2 in STRING.finditer(x)) for x in lines[first - 1:last])
        cls = _class_above(lines, n)
        if any(re.search(r"authentication_classes\s*=\s*[\[(]\s*\w", x) for x in lines[first - 1:last]):
            return None             # its own authentication class: it signs callers in another way
    elif form == "class" and any(re.search(r"method\s*(==|in)\s*.*[\"'](GET|HEAD|OPTIONS)", x) for x in lines[max(0, n - 3):n - 1]):
        return None                 # sign-in off for reading only (`if request.method == "GET"`)
    elif form == "class":
        cls = _class_above(lines, n)
        start = next((i for i in range(n, 0, -1) if CLASS.match(lines[i - 1])), n)
        body = lines[start - 1:min(len(lines), start + 80)]
        if not cls or BASE_CLASS.search(cls) or re.search(r"(^|/)base\.\w+$", path) or any(re.search(r"\bBase (for|of|class)\b", x) for x in body[:4]):
            return None             # a base class's defaults, which its subclasses override
        if any(AUTH_IN_BODY.search(x) for x in body):
            return None             # it signs callers in itself, in its handler
        if any(OWN_AUTH.match(x) and not EMPTY.search(x) for x in body):
            return None             # its own authentication class: it signs callers in another way
        if any(SIGNED.search(x) for x in body):
            return None             # a webhook that verifies a signature
    elif form == "function":
        first, last = _decorator_block(lines, n)
        name = _name_below(lines, n)
        route_text = " ".join(" ".join(m2.group(0) for m2 in STRING.finditer(x)) for x in lines[first - 1:last])
        cls = _class_above(lines, n) if t[:1].isspace() else ""
    elif form == "matcher":
        route_text = m.group(1) if m.groups() else t
    elif form == "rails":
        cls = _class_above(lines, n)
        route_text = t[m.end():]
        if "only:" not in route_text and "only =>" not in route_text:
            return None             # for the whole controller: a base or public controller, not one route
    if _public(name, cls, route_text, path.rsplit("/", 1)[-1]) or _said_public(lines, n):
        return None
    if not _writes(lines, n, form, t, m):
        return None             # a route that only reads: public reads are nearly always on purpose
    return {"reader": "auth_off", "kind": "auth", "line": n, "name": name or cls, "shape": m.group(0).strip()[:80]}


def scan(path: str, lines: list[str], added: list[int], st: dict | None = None) -> list[dict]:
    """The hits on the added lines of one file: [{reader, kind (tls, token, auth), line, name, shape}]. Pure: `lines` is
    the file as it is now, `added` the line numbers the change adds."""
    st = st or {}
    if not readable(path):
        return []
    docs = _docstrings(lines) if path.endswith(".py") else set()
    out: list[dict] = []
    seen: set = set()
    for n in sorted(set(added)):
        if not 0 < n <= len(lines) or n in docs:
            continue
        t = lines[n - 1]
        if len(t) > 400 or COMMENT.match(t):
            continue
        if on(st, "verify_off"):
            for kind, pats in (("token", TOKEN), ("tls", TLS)):
                hit = next((m for p in pats for m in [p.search(t)] if m and not _in_string(t, m.start(), m.end())
                            or (m and kind == "token" and m.group(0).startswith(("'", '"')))), None)
                if hit is None:
                    continue
                if _behind_option(lines, n) or (kind == "token" and _peek(lines, n)) or (
                        "rejectUnauthorized" in hit.group(0) and any("requestCert" in x for x in lines[max(0, n - 6):n + 5])) or (
                        "InsecureSkipVerify" in hit.group(0) and any(re.search(r"VerifyPeerCertificate|VerifyConnection", x) for x in lines[max(0, n - 8):n + 8])) or (
                        "InsecureSkipVerify" in hit.group(0) and any("AcceptOptions" in lines[i - 1] for i in range(max(1, n - 3), n))):
                    break           # behind a switch; or a token read unverified on purpose before it is verified
                k = "token" if kind == "token" or (hit.group(0).startswith("verify") and JWT.search(t)) else "tls"
                # one statement is one question: a hit within 3 lines of the last one is the same place
                if not any(r == "verify_off" and 0 <= n - m <= 3 for m, r in seen):
                    seen.add((n, "verify_off"))
                    out.append({"reader": "verify_off", "kind": k, "line": n, "name": _enclosing(lines, n), "shape": hit.group(0).strip()[:80]})
                break
        if on(st, "auth_off"):
            for pat, form in AUTH:
                got = _auth_hit(path, lines, n, pat, form)
                if got and not any(r == "auth_off" and (m == n or (got["name"] and m == got["name"])) for m, r in seen):
                    seen.add((n, "auth_off"))
                    seen.add((got["name"], "auth_off"))     # one route or view is one question
                    out.append(got)
                    break
    return out


def _peek(lines: list[str], n: int) -> bool:
    """A token read without its signature on purpose: the code says so (`unverified`) on the line, in the six lines above,
    or in its function's name or first lines (a docstring)."""
    if any(UNVERIFIED.search(lines[i - 1]) for i in range(max(1, n - 6), n + 1)):
        return True
    name = _enclosing(lines, n)
    if UNVERIFIED.search(name):
        return True
    for i in range(n - 1, max(0, n - 40), -1):
        if DEF.match(lines[i - 1]) and re.match(r"\s*(async\s+)?def\s", lines[i - 1]):
            return any(UNVERIFIED.search(x) for x in lines[i:i + 4])
    return False


def _enclosing(lines: list[str], n: int) -> str:
    ind = len(lines[n - 1]) - len(lines[n - 1].lstrip())
    for i in range(n - 1, 0, -1):
        t = lines[i - 1]
        if t.strip() and len(t) - len(t.lstrip()) < ind:
            m = DEF.match(t) or CLASS.match(t)
            if m:
                return m.groups()[-1]
            ind = len(t) - len(t.lstrip())
    return ""


def _sha(*parts) -> str:
    return hashlib.sha256("\x1f".join(str(p) for p in parts).encode("utf-8", "replace")).hexdigest()


def candidate(path: str, hit: dict, text: str) -> dict:
    """A reader's hit as a possible question (again.py's candidate shape), kept by rule: the picker may reword it, never drop it."""
    at = f"{path}:{hit['line']}"
    return {"id": "k_" + _sha("check", "exception", path, hit["name"], hit["kind"], hit["shape"])[:12], "check": "exception",
            "file": path, "line": int(hit["line"]), "where": at, "symbol": hit["name"],
            "ask": rules.EXCEPTION_ASKS[hit["kind"]].format(at=f"`{at}`"), "why": WHY, "cost": COST,
            "evidence": hit["shape"], "score": SCORE, "tier": 1,
            "fingerprint": _sha("check", "exception", " ".join(text.split()), hit["kind"])[:16],
            "slot": _sha("check-slot", "exception", path, hit["name"], hit["kind"])[:16],
            "kept": f"CodeCop's {'sign-in' if hit['reader'] == 'auth_off' else 'verification'} reader: {hit['shape']}"}


def added_of(root: Path, ch: dict) -> dict[str, tuple[list[str], list[int]]]:
    """{path: (the file's lines now, the line numbers the change adds)} for the change's files the readers read."""
    out = {}
    for f in ch.get("files") or []:
        path = f.get("path") or ""
        if f.get("status") == "deleted" or not readable(path):
            continue
        try:
            lines = (Path(root) / path).read_text(errors="replace").splitlines()
        except OSError:
            continue
        nums = [n for a, b in f.get("lines") or [] for n in range(a, b + 1)] if f.get("lines") else (
            list(range(1, len(lines) + 1)) if f.get("untracked") or f.get("status") == "added" else [])
        if nums:
            out[path] = (lines, nums)
    return out


def candidates(root: Path, ch: dict, st: dict) -> list[dict]:
    """The readers' possible questions on the change's added lines (none when both readers are off)."""
    if not any(on(st, r) for r in READERS):
        return []
    out = []
    for path, (lines, nums) in added_of(root, ch).items():
        for h in scan(path, lines, nums, st):
            out.append(candidate(path, h, lines[h["line"] - 1]))
    return out


def raise_for(root: Path, ch: dict, st: dict, cands: list[dict], shown: set[str]) -> list[dict]:
    """The possible questions with the readers' own: a hit an exception note already covers is left out, unless it was
    shown for this change before (then it stays, and closes by the note). Ranked again by score."""
    from .. import exceptions as X
    mine = candidates(root, ch, st)
    if not mine:
        return cands
    try:
        excs = X.exceptions_for(root, sorted({c["file"] for c in mine}))
    except Exception:       # noqa: BLE001 -- nothing recorded can be read: every hit is asked
        excs = []
    mine = [c for c in mine if c["id"] in shown or X.covering(excs, c["file"], c["line"]) is None]
    ids = {c["id"] for c in cands}
    out = list(cands) + [c for c in mine if c["id"] not in ids]
    out.sort(key=lambda c: (-int(c.get("score") or 0), int(c.get("tier") or 2), c["file"], int(c["line"])))
    for i, c in enumerate(out, 1):
        c["rank"] = i
    return out


def close(rows: list[dict], root: Path) -> None:
    """A Security exception row whose line an exception note covers gets `detail.closed`: Claimed (recorded by the agent)
    or Approved (a person confirmed it), with the note's words (rules.closed_of)."""
    from .. import exceptions as X
    mine = [it for it in rows if it.get("check") == "exception"]
    if not mine:
        return
    try:
        excs = X.exceptions_for(root, sorted({it["file"] for it in mine}))
    except Exception:       # noqa: BLE001 -- the rows stay open
        return
    for it in mine:
        x = X.covering(excs, it["file"], int(it.get("line") or 0))
        if x is None:
            continue
        it.setdefault("detail", {})["closed"] = {
            "status": "approved" if x["confirmed"] else "claimed",
            "result": f"Recorded as a security exception ({x['id']}): {x['what'].rstrip('.')}, on purpose: {x['why'].rstrip('.')} ({x['state']})"
                      + X.marks(x)}
