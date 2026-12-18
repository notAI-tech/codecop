"""Security exceptions (exceptions.py, proofs/secreaders.py, docs/learnings.md): a note of kind exception, checked and
never holding a secret's value; recorded by the agent until a person confirms it; Stale when its cited line changes and
Past its date when `until` has passed; `context`'s "Known here"; the two readers on a change's added lines and the
Question row they raise, closed by the note; the pull-request comment's line. Names are invented."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from codecop import exceptions as X, learnings as L, mcpserver, proofs, statedir
from codecop.proofs import brief, rules, secreaders as SR

ROUTES = ("from ninja import Router\n\nrouter = Router()\n\n\n"
          "@router.get('/orders/{code}')\ndef order(request, code: str):\n    return {}\n")
ADDED = ("\n\n@router.post('/orders/{code}/items', auth=None)\ndef add_item(request, code: str):\n    return {}\n")


def repo(tmp: Path, base: dict, change: dict) -> Path:
    tmp.mkdir(parents=True, exist_ok=True)

    def write(files):
        for p, t in files.items():
            f = tmp / p
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(t)

    def git(*a):
        subprocess.run(["git", "-C", str(tmp), *a], check=True, capture_output=True)
    git("init", "-q", "-b", "main")
    write(base)
    git("add", "-A")
    git("-c", "user.email=a@example.invalid", "-c", "user.name=a", "commit", "-qm", "base")
    write(change)
    return tmp


def call(srv, name: str, args: dict) -> dict:
    return srv.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}})["result"]


def text(res: dict) -> str:
    return res["content"][0]["text"]


def store_of(root: Path) -> L.Store:
    st = L.Store(root, statedir.out_dir(root, migrate=False))
    st.load()
    return st


# ---- the fields, the refusal of a secret's value, the states ----------------------------------------------------------------

def test_fields_are_checked_and_a_credential_s_value_is_refused_never_stored():
    ok = rules.exception_fields({"what": "POST /internal/reindex has no sign-in check", "path": "./app/internal.py:12",
                                 "why": "reachable only inside the VPN", "topic": "auth", "until": "2027-03-31"})
    assert (ok["path"], ok["line"], ok["topic"], ok["accepted_by"]) == ("app/internal.py", 12, "auth", "")
    for bad, says in (({"path": "a.py", "line": 3, "why": "y"}, "`what`"), ({"what": "w", "path": "a.py", "line": 3}, "`why`"),
                      ({"what": "w", "path": "a.py", "why": "y"}, "`line`"), ({"what": "w", "path": "../etc/x", "line": 1, "why": "y"}, "`path`"),
                      ({"what": "w", "path": "a.py", "line": 1, "why": "y", "topic": "cors"}, "`topic`")):
        with pytest.raises(ValueError, match=says):
            rules.exception_fields(bad)
    for leak in ('the admin password is "hunter22"', "falls back to token=abc123def", "uses postgres://app:pw@db/app",
                 "key sk-abcdefghijklmnop1234", "-----BEGIN RSA PRIVATE KEY-----"):
        with pytest.raises(ValueError, match="Never write the secret itself"):
            rules.exception_fields({"what": "a default credential", "path": "a.py", "line": 1, "why": leak, "topic": "secret"})
    # the setting's name is fine
    assert rules.exception_fields({"what": "admin user falls back to ADMIN_PASSWORD's default", "path": "a.py", "line": 1,
                                   "why": "only on the demo box", "topic": "secret"})
    assert rules.secret_in("verify_ssl off for the config client") == ""


def test_states_confirm_and_past_its_date():
    v = rules.clean_exception({"exception": {"what": "w", "path": "a.py", "line": 2, "why": "y", "until": "2026-01-31", "topic": "origin",
                                             "line_sha": "0123456789abcdef", "junk": 1}})
    ex = v["exception"]
    assert "junk" not in ex and ex["line_sha"] == "0123456789abcdef"
    assert rules.exception_state(ex, "claimed") == rules.RECORDED_BY_AGENT and not rules.exception_confirmed(ex, "claimed")
    assert rules.past_its_date(ex, "2026-12-14") and not rules.past_its_date(ex, "2026-01-30")
    assert not rules.past_its_date({**ex, "until": "the vendor fixes its certificate"}, "2030-01-01")
    done = rules.confirm_exception(v, "asha", "2026-11-02")["exception"]
    assert rules.exception_state(done) == "confirmed by asha, 2026-11-02" and rules.exception_confirmed(done)
    assert rules.clean_exception({"exception": {"what": "w"}}) is None and rules.clean_exception(None) is None


# ---- note, context, stale, accept ---------------------------------------------------------------------------------------------

def test_note_records_an_exception_and_context_shows_it_confirmed_first(tmp_path):
    root = repo(tmp_path / "r", {"app/routes.py": ROUTES, "app/net.py": "import ssl\n\nctx = ssl.create_default_context()\nctx.verify_mode = ssl.CERT_NONE\n",
                                 "app/cors.py": "ORIGINS = ['*']\n", "app/other/x.py": "A = 1\n", "lib/far.py": "B = 2\n"}, {})
    srv = mcpserver.Server(None, None, root=root, extended=True)
    got = call(srv, "note", {"kind": "exception", "what": "GET /orders/{code} has no sign-in check", "path": "app/routes.py", "line": 6,
                             "why": "the code is a signed link", "until": "2027-03-31", "topic": "auth"})
    assert not got["isError"], text(got)
    assert "security exception at app/routes.py:6 (sign-in), recorded by the agent, not yet confirmed" in text(got)
    assert not (root / ".codecop-learnings").exists()           # CodeCop's store, never the code
    refused = call(srv, "note", {"kind": "exception", "what": "default admin login", "path": "app/routes.py", "line": 6,
                                 "why": 'the password is "hunter22" on staging', "topic": "secret"})
    assert refused["isError"] and "Never write the secret itself" in text(refused) and "hunter22" not in str(store_of(root).entries())
    assert call(srv, "note", {"kind": "exception", "what": "w", "path": "app/nope.py", "line": 1, "why": "y"})["isError"]
    assert "has 8 lines" in text(call(srv, "note", {"kind": "exception", "what": "w", "path": "app/routes.py", "line": 99, "why": "y"}))
    for path, line, what in (("app/net.py", 4, "TLS checks off for the config client"), ("app/cors.py", 1, "Any origin may call"),
                             ("app/other/x.py", 1, "Something else"), ("lib/far.py", 1, "Elsewhere")):
        assert not call(srv, "note", {"kind": "exception", "what": what, "path": path, "line": line, "why": "on the private network",
                                      "topic": "verification"})["isError"]
    # written again: the same one revised, not two
    call(srv, "note", {"kind": "exception", "what": "Any origin may call", "path": "app/cors.py", "line": 1, "why": "public read API", "topic": "origin"})
    assert len([e for e in store_of(root).entries() if e["kind"] == "exception"]) == 5
    st = store_of(root)
    (net,) = [e for e in st.entries() if "app/net.py" in e["text"]]
    st.accept(net["id"], by="user:asha")
    ctx = text(call(srv, "context", {"files": ["app/routes.py"]}))
    known = [ln for ln in ctx.splitlines() if ln.startswith("Known here: ")]
    assert len(known) == 3 and known[0].startswith("Known here: `app/net.py:4`: TLS checks off for the config client") and "confirmed by asha" in known[0]
    assert any("`app/routes.py:6`: GET /orders/{code} has no sign-in check, on purpose: the code is a signed link, until 2027-03-31 "
               "(recorded by the agent, not yet confirmed)" in ln for ln in known)
    assert "1 more security exception here" in ctx and "lib/far.py" not in ctx
    assert [x["path"] for x in X.exceptions_for(root, ["app"], topic="origin")] == ["app/cors.py"]
    assert [x["confirmed"] for x in X.exceptions_for(root, ["app/net.py"])] == [True]


def test_stale_when_the_cited_line_changes_a_moved_line_stands_and_past_its_date_is_shown(tmp_path):
    root = repo(tmp_path / "r", {"app/net.py": "import ssl\n\nctx = ssl.create_default_context()\nctx.verify_mode = ssl.CERT_NONE\n"}, {})
    srv = mcpserver.Server(None, None, root=root, extended=True)
    call(srv, "note", {"kind": "exception", "what": "TLS checks off", "path": "app/net.py", "line": 4, "why": "self-signed peer",
                       "until": "2026-01-01", "topic": "verification"})
    (x,) = X.exceptions_for(root, None)
    assert not x["stale"] and x["past_date"] and "Past its date (until 2026-01-01)" in X.line_of(x)
    (root / "app/net.py").write_text("import ssl\n# a comment\n\nctx = ssl.create_default_context()\nctx.verify_mode = ssl.CERT_NONE\n")
    (x,) = X.exceptions_for(root, None)
    assert (x["line"], x["cited_line"], x["stale"]) == (5, 4, False)       # moved: it follows the line
    (root / "app/net.py").write_text("import ssl\n\nctx = ssl.create_default_context()\nctx.verify_mode = ssl.CERT_REQUIRED\n")
    (x,) = X.exceptions_for(root, None)
    assert x["stale"] and "changed" in x["stale_why"] and "Stale: the line it cites (app/net.py:4) changed" in X.line_of(x)
    # the upkeep marks the note itself stale; nothing is deleted
    st = store_of(root)
    rep = L.upkeep(st, dry_run=False)
    assert [s["why"] for s in rep["stale"]] == ["the line it cites (app/net.py:4) changed"]
    assert [e["status"] for e in store_of(root).entries()] == ["stale"]


def test_a_dismissed_one_is_never_returned_and_the_console_s_copy_wins_when_confirmed(tmp_path, monkeypatch):
    root = repo(tmp_path / "r", {"app/a.py": "A = 1\nB = 2\n"}, {})
    srv = mcpserver.Server(None, None, root=root, extended=True)
    call(srv, "note", {"kind": "exception", "what": "Open origin", "path": "app/a.py", "line": 1, "why": "public API", "topic": "origin"})
    call(srv, "note", {"kind": "exception", "what": "Second", "path": "app/a.py", "line": 2, "why": "public API", "topic": "origin"})
    there = []
    for e in store_of(root).entries():
        v = rules.clean_exception(e["value"])
        if "Open origin" in e["text"]:
            there.append({**e, "id": "L-0000aaaa", "basis": "user", "value": rules.confirm_exception(v, "asha", "2026-12-01")})
        else:
            there.append({**e, "id": "L-0000bbbb", "status": "retired"})
    monkeypatch.setattr(X, "_console", lambda root: there)
    got = X.exceptions_for(root, ["app"])
    assert [(x["what"], x["confirmed"], x["from"]) for x in got] == [("Open origin", True, "console")]
    assert got[0].get("line_sha")      # the local copy's hash of the cited line is kept


# ---- the readers --------------------------------------------------------------------------------------------------------

def hits(path: str, src: str, st=None) -> list[tuple]:
    lines = src.splitlines()
    return [(h["kind"], h["line"]) for h in SR.scan(path, lines, list(range(1, len(lines) + 1)), st)]


@pytest.mark.parametrize("path,src,want", [
    # verification off, per language
    ("internal/client.go", "cfg := &tls.Config{InsecureSkipVerify: true}\n", [("tls", 1)]),
    ("app/net.py", "import ssl\nctx.verify_mode = ssl.CERT_NONE\nctx.check_hostname = False\n", [("tls", 2)]),     # one statement, one question
    ("app/fetch.py", "r = requests.get(url, verify=False)\n", [("tls", 1)]),
    ("src/agent.ts", "const agent = new https.Agent({ rejectUnauthorized: false });\n", [("tls", 1)]),
    ("src/client.rs", "let c = Client::builder().danger_accept_invalid_certs(true).build()?;\n", [("tls", 1)]),
    ("app/auth.py", "claims = jwt.decode(t, key, options={\"verify_signature\": False})\n", [("token", 1)]),
    ("src/auth.ts", "jwt.verify(token, key, { ignoreExpiration: true });\n", [("token", 1)]),
    ("src/Http.java", "builder.setSSLHostnameVerifier(NoopHostnameVerifier.INSTANCE);\n", [("tls", 1)]),
    # sign-in off on one route, per framework
    ("apps/api/routes.py", ROUTES + ADDED, [("auth", 11)]),
    ("apps/views.py", "class AuditView(APIView):\n    permission_classes = [AllowAny]\n\n    def post(self, request):\n        pass\n", [("auth", 2)]),
    ("apps/views.py", "class ExportView(APIView):\n    authentication_classes = []\n\n    def delete(self, request):\n        pass\n", [("auth", 2)]),
    ("apps/views.py", "@api_view(['POST'])\n@permission_classes([AllowAny])\ndef reindex(request):\n    pass\n", [("auth", 2)]),
    ("apps/views.py", "@login_not_required\ndef report(request):\n    pass\n", [("auth", 1)]),
    ("src/orders.controller.ts", "  @Public()\n  @Post(':id/items')\n  addItem(@Param('id') id: string) {}\n", [("auth", 1)]),
    ("src/Orders.cs", "    [AllowAnonymous]\n    [HttpPost(\"items\")]\n    public IActionResult AddItem() { }\n", [("auth", 1)]),
    ("src/Sec.java", "http.authorizeHttpRequests(a -> a.requestMatchers(\"/admin/reindex\").permitAll());\n", [("auth", 1)]),
    ("app/controllers/orders_controller.rb", "class OrdersController < ApplicationController\n  skip_before_action :authenticate_user!, only: [:export]\n", [("auth", 2)]),
    ("routes/web.php", "Route::post('/orders/items', [C::class, 'store'])->withoutMiddleware('auth');\n", [("auth", 1)]),
])
def test_the_two_readers_per_framework(path, src, want):
    assert hits(path, src) == want


@pytest.mark.parametrize("path,src,why", [
    ("tests/test_client.py", "r = requests.get(url, verify=False)\n", "a test"),
    ("internal/client_test.go", "cfg := &tls.Config{InsecureSkipVerify: true}\n", "a test"),
    ("examples/fetch.py", "r = requests.get(url, verify=False)\n", "an example"),
    ("scripts/seed.py", "r = requests.get(url, verify=False)\n", "a script"),
    ("conf/settings/devel.py", "r = requests.get(url, verify=False)\n", "local development settings"),
    ("docker-compose.yml", "      - NODE_TLS_REJECT_UNAUTHORIZED=0\n", "a local-development file"),
    ("app/fetch.py", "# requests.get(url, verify=False) used to be here\n", "a comment"),
    ("app/fetch.py", "def f():\n    \"\"\"Never call requests.get(url, verify=False).\n    \"\"\"\n", "a docstring"),
    ("app/rules.py", "RULE = \"InsecureSkipVerify: true\"\n", "text inside a string"),
    ("app/fetch.py", "if settings.INSECURE_TLS:\n    r = requests.get(url, verify=False)\n", "a branch over a setting"),
    ("src/db.ts", "ssl: config.allowSelfSigned ? { rejectUnauthorized: false } : true,\n", "a branch over an option"),
    ("app/fetch.py", "r = requests.get(url, verify=settings.VERIFY)\n", "a value read from a setting"),
    ("apps/api/routes.py", "@router.post('/login', auth=None)\ndef login(request):\n    pass\n", "a login route"),
    ("apps/api/routes.py", "@router.post('/hooks/stripe', auth=None)\ndef stripe_webhook(request):\n    pass\n", "a webhook"),
    ("apps/api/routes.py", "@router.get('/healthz', auth=None)\ndef healthz(request):\n    pass\n", "a health check"),
    ("apps/api/client.py", "resp = http.post(url, json=body, auth=None)\n", "auth=None of an HTTP client, not a route"),
    ("apps/views.py", "class SignupView(APIView):\n    permission_classes = [AllowAny]\n", "a signup view"),
    ("apps/views.py", "class BaseAPIView(APIView):\n    authentication_classes = []\n", "a base class's defaults"),
    ("apps/views.py", "class SlackEvents(APIView):\n    authentication_classes = [SlackSignature]\n    permission_classes = [AllowAny]\n",
     "its own authentication class"),
    ("src/auth.controller.ts", "  @Public()\n  @Post('login')\n  login(@Body() b: LoginDto) {}\n", "a login route"),
    ("src/Sec.java", "http.authorizeHttpRequests(a -> a.requestMatchers(\"/actuator/health\").permitAll());\n", "a health check"),
    ("app/controllers/public_controller.rb", "class PagesController < ApplicationController\n  skip_before_action :authenticate_user!\n",
     "a whole controller, not one route"),
    ("src/db.ts", "  ssl: process.env.DB_SSL_SELF_SIGNED === 'true'\n    ? {\n        rejectUnauthorized: false,\n      }\n    : undefined,\n",
     "a ternary over a setting split over lines"),
    ("src/runtime.ts", "  skipTlsVerification: () => {\n    process.env.NODE_TLS_REJECT_UNAUTHORIZED = '0'\n  },\n", "an opt-in flag's handler"),
    ("app/tokens.py", "def kid_of(token):\n    unverified = jwt.decode(token, options={\"verify_signature\": False})\n", "a token peeked at unverified"),
    ("internal/ws.go", "c, err := websocket.Accept(w, r, &websocket.AcceptOptions{\n\tInsecureSkipVerify: true,\n})\n", "a websocket's Origin check"),
    ("apps/api/base.py", "class PartnerView(APIView):\n    authentication_classes = []\n", "a base module's defaults"),
    ("apps/views.py", "class Bridge(APIView):\n    authentication_classes = []\n    permission_classes = [AllowAny]\n\n"
     "    def post(self, request):\n        user = _authenticate_bearer(request.META['HTTP_AUTHORIZATION'])\n", "signs callers in its handler"),
    ("apps/views.py", "class Catalog(APIView):\n    # Public: read before the user signs in.\n    permission_classes = [AllowAny]\n", "said public"),
    ("apps/views.py", "class UserViewSet(ViewSet):\n    @action(\n        methods=['POST'],\n        permission_classes=[AllowAny],\n    )\n"
     "    def verify_email(self, request):\n        pass\n", "the email check of a sign-up"),
    ("frontend/codegen.cjs", "process.env.NODE_TLS_REJECT_UNAUTHORIZED = '0';\n", "build tooling"),
    ("apps/api/routes.py", "@router.get('/orders/{code}', auth=None)\ndef order(request, code):\n    pass\n", "a route that only reads"),
    ("apps/views.py", "class BoardView(APIView):\n    permission_classes = [AllowAny]\n\n    def get(self, request):\n        pass\n", "a view that only reads"),
    ("app/controllers/orders_controller.rb", "class OrdersController < ApplicationController\n  skip_before_action :authenticate_user!, only: [:index, :show]\n",
     "Rails actions that only read"),
    ("src/server.ts", "const s = https.createServer({\n  requestCert: true,\n  rejectUnauthorized: false,\n}, handler);\n",
     "a server that checks client certificates per request"),
    ("internal/store.go", "if settings.SkipVerify {\n\treturn &Options{\n\t\tClient: &http.Client{\n\t\t\tTransport: &http.Transport{\n"
     "\t\t\t\tTLSClientConfig: &tls.Config{InsecureSkipVerify: true},\n\t\t\t},\n\t\t},\n\t}\n}\n", "deep under a branch over a setting"),
    ("web/public/libraries/jsonwebtoken@8.5.1.js", "r.algorithms = [\"none\"];\n", "a vendored library"),
    ("e2e-tests/lib/util.ts", "process.env.NODE_TLS_REJECT_UNAUTHORIZED = '0';\n", "end-to-end tests"),
    ("internal/splunk.go", "func clientFor(f map[string]string) *http.Client {\n\tif f[\"ssl_verify\"] != \"false\" {\n\t\treturn c.http\n\t}\n"
     "\tt := base.Clone()\n\tt.TLSClientConfig = &tls.Config{InsecureSkipVerify: true}\n", "after a guard that returns unless a setting says so"),
    ("internal/connect.go", "cfg := &tls.Config{\n\tInsecureSkipVerify:    true,\n\tVerifyPeerCertificate: verifyPeer(roots),\n}\n",
     "Go's own check replaced by a custom one"),
    ("app/fed.py", "decode_unvalidated = jwt.decode(assertion, options={\"verify_signature\": False})\n", "a token peeked at"),
    ("apps/api.py", "class Duo(ViewSet):\n    @action(\n        methods=['POST'],\n        authentication_classes=[FlowActive],\n"
     "        permission_classes=[AllowAny],\n    )\n    def enroll(self, request):\n        pass\n", "its own authentication class on the action"),
    ("apps/assets.py", "class AssetView(APIView):\n    def get_permissions(self):\n        if self.request.method == 'GET':\n"
     "            permission_classes = [AllowAny]\n\n    def post(self, request):\n        pass\n", "sign-in off for reading only"),
])
def test_the_readers_skip(path, src, why):
    assert hits(path, src) == [], why


def test_each_reader_can_be_turned_off():
    src = ROUTES + ADDED + "\nr = requests.get(url, verify=False)\n"
    assert {k for k, _ in hits("apps/api/routes.py", src)} == {"auth", "tls"}
    assert {k for k, _ in hits("apps/api/routes.py", src, {"security_auth_off": False})} == {"tls"}
    assert hits("apps/api/routes.py", src, {"security_auth_off": False, "security_verify_off": False}) == []


# ---- the Question row and how it closes ---------------------------------------------------------------------------------------

def _rows(doc: dict) -> list[dict]:
    return [it for it in doc["items"] if it.get("check") == "exception"]


def test_an_unrecorded_auth_off_route_is_one_question_closed_by_the_note_then_approved_by_a_person(tmp_path):
    root = repo(tmp_path / "r", {"apps/api/routes.py": ROUTES}, {"apps/api/routes.py": ROUTES + ADDED})
    doc = proofs.what_to_prove(root)
    (row,) = _rows(doc)
    assert row["what"] == ("This route is reachable without signing in (`apps/api/routes.py:11`). On purpose? Record why with note "
                           "{kind: \"exception\", path, line, topic: \"auth\", what, why, until}, or add the check.")
    assert row["words"] == rules.NO_PROOF and row["counted"] == "optional" and not row.get("required")
    with pytest.raises(ValueError, match="record it as a security exception instead"):
        proofs.prove(root, row["id"], answer={"on_purpose": "yes", "why": "-", "at": "apps/api/routes.py:11"})
    srv = mcpserver.Server(None, None, root=root, extended=True)
    assert not call(srv, "note", {"kind": "exception", "what": "POST /orders/{code}/items takes no sign-in", "path": "apps/api/routes.py",
                                  "line": 11, "why": "the warehouse scanner posts from the private network", "topic": "auth"})["isError"]
    (row,) = _rows(proofs.what_to_prove(root))
    assert row["words"] == "Claimed" and "Recorded as a security exception" in row["proof"][0]["result"]
    assert "recorded by the agent, not yet confirmed" in row["proof"][0]["result"]
    st = store_of(root)
    st.accept(next(e["id"] for e in st.entries() if e["kind"] == "exception"), by="user:asha")
    (row,) = _rows(proofs.what_to_prove(root))
    assert row["words"] == "Approved" and "confirmed by asha" in row["proof"][0]["result"]
    # the line goes away: the question is no longer raised (still listed, never required)
    (root / "apps/api/routes.py").write_text(ROUTES + ADDED.replace(", auth=None", ""))
    (row,) = _rows(proofs.what_to_prove(root))
    assert row.get("gone") and row["change"] == rules.GONE


def test_a_line_already_recorded_raises_no_question_and_the_setting_turns_the_reader_off(tmp_path):
    root = repo(tmp_path / "r", {"apps/api/routes.py": ROUTES}, {"apps/api/routes.py": ROUTES + ADDED})
    srv = mcpserver.Server(None, None, root=root, extended=True)
    call(srv, "note", {"kind": "exception", "what": "POST items takes no sign-in", "path": "apps/api/routes.py", "line": 11,
                       "why": "private network only", "topic": "auth"})
    assert _rows(proofs.what_to_prove(root)) == []
    root2 = repo(tmp_path / "r2", {"apps/api/routes.py": ROUTES}, {"apps/api/routes.py": ROUTES + ADDED,
                                                                    "codecop.toml": "[prove]\nsecurity_auth_off = false\n"})
    assert _rows(proofs.what_to_prove(root2)) == []


# ---- the pull-request comment ---------------------------------------------------------------------------------------------------

def test_the_comment_says_one_line_only_for_an_unconfirmed_exception_the_change_adds(tmp_path):
    root = repo(tmp_path / "r", {"apps/api/routes.py": ROUTES, "app/old.py": "X = 1\n"}, {"apps/api/routes.py": ROUTES + ADDED})
    srv = mcpserver.Server(None, None, root=root, extended=True)
    call(srv, "note", {"kind": "exception", "what": "POST items takes no sign-in", "path": "apps/api/routes.py", "line": 11,
                       "why": "private network only", "topic": "auth"})
    doc = proofs.what_to_prove(root)
    assert doc["exceptions"]["unconfirmed"] == 1 and doc["exceptions"]["added"][0]["path"] == "apps/api/routes.py"
    s = {"items": doc["items"], "strip": {}, "exceptions": doc["exceptions"]}
    lines = brief.section(s)
    assert "1 security exception added, not confirmed · [view](codecop:exceptions)" in lines
    assert "1 security exception added, not confirmed\n" in brief.unlink("\n".join(lines) + "\n")
    assert "(https://c.example/o/acme/learnings?view=exceptions)" in brief.unlink("\n".join(lines), exceptions_url="https://c.example/o/acme/learnings?view=exceptions")
    st = store_of(root)
    st.accept(next(e["id"] for e in st.entries() if e["kind"] == "exception"), by="user:asha")
    doc = proofs.what_to_prove(root)
    assert doc["exceptions"]["unconfirmed"] == 0
    assert not any("security exception" in ln for ln in brief.section({"items": doc["items"], "strip": {}, "exceptions": doc["exceptions"]}))
    # an exception on a file the change does not touch is not the change's
    assert X.change_part(root, {"files": [], "base": "HEAD"}) == {"added": [], "unconfirmed": 0}
