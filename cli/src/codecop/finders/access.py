"""Who may act on what.

object_access: (1) the caller's own user id written or passed where another entity's id belongs (`employee_id =
current_user.id`); (2) a route that changes an object named by an id in its path or query (PUT/PATCH/DELETE/POST with
`:id`, `{id}`, `<int:pk>`): the question asks whether the object's owner, tenant or a block is checked against the caller.
token_trust: where a token is verified: does the check re-read the account (disabled, deleted, role, token version)?
client_ip: where the client's address is derived (X-Forwarded-For, a split of the remote address, a limiter's key).
"""

from __future__ import annotations

import re

from . import place

PRINCIPAL = r"(?:current_user|currentUser|request\.user|req\.user|ctx\.user|auth_user|authUser|principal|me|claims|token_data|" \
            r"payload|session\.user|user|identity|jwt_user|requester)\s*(?:\.|\[\s*['\"])(?:id|sub|user_?id|userId|ID|Sub|UserID)\b"
NOT_USER_FIELD = re.compile(r"(?i)^(?:user|owner|created|creat|author|actor|requester|request|updated|modified|by|uid|sub|"
                            r"current|auth|principal|account|me|self|session|token|caller|login|initiator|sender|from|"
                            r"submitted|reviewer|approver|decided|performed|recorded|uploaded|added|assigned_by|invited_by|deleted)")
ASSIGN = re.compile(rf"\b([A-Za-z]\w*?)(_id|Id|ID)\s*(?:=|:)\s*(?:await\s+)?{PRINCIPAL}")
ID_ROUTE = re.compile(r"(?i)^(PUT|PATCH|DELETE|POST)\s+\S*(?::\w*id\b|\{\w*id\}|<(?:int:|uuid:|str:)?\w*(?:id|pk)>|:\w+Id\b|\{\w+Id\})")
FALLBACK = re.compile(rf"\b\w+(?:_id|Id|ID)\s*(?:or|\|\||\?\?)\s*{PRINCIPAL}")
PY_WRITE_ROUTE = re.compile(r"^\s*@\w+\.(?:post|put|patch|delete)\(", re.M)
JWT = re.compile(r"\bjwt\.(?:verify|decode|Parse|ParseWithClaims|parse)\s*\(|\bjwtService\.verify\w*\(|\bjwtVerify\(|\bverify_jwt\w*\(|"
                 r"\bdecode_(?:access_)?token\(|\bverify_(?:access_)?token\(|extends\s+PassportStrategy\(\s*Strategy|"
                 r"\bVerifyToken\(|\bParseToken\(|\bValidateToken\(|\bjwt\.ParseWith\w*\(|\.verifyIdToken\(|\bgetToken\(\s*\{")
DB_READ = re.compile(r"(?i)\.(?:find\w*|get\w*|first|query\w*|select|filter|where|QueryRow\w*|load\w*)\s*\(|\bSELECT\b")
CLIENT_IP = re.compile(r"(?i)x-forwarded-for|x-real-ip|RemoteAddr\b[^\n]*(?:Split|split|LastIndex)|strings\.Split\(\s*\w+\.RemoteAddr|"
                       r"\bkeyGenerator\s*[:(]|\bkey_func\s*=|\bKeyFunc\s*[:=]|getClientIp|get_client_ip|clientIP\(|ClientIP\(|"
                       r"\brequest\.client\.host\b|\breq\.ip\b|\breq\.ips\b|trust\s*proxy")


def find(ctx) -> list[dict]:
    out = []
    for s in ctx.sources():
        for n, m in s.finditer(ASSIGN):
            stem = m.group(1)
            if NOT_USER_FIELD.match(stem) or stem.lower() in ("id", "user"):
                continue
            out.append(place("object_access", s, n, [f"the caller's own id used as {stem}{m.group(2)}: {s.line(n).strip()[:160]}"]))
        for n, m in s.finditer(FALLBACK):
            out.append(place("object_access", s, n, [f"an id the caller may name, defaulting to the caller: {s.line(n).strip()[:160]}"]))
        if s.lang == "python":
            for n, m in s.finditer(PY_WRITE_ROUTE):
                f = s.func_at(n + 1) or s.func_at(n + 2)
                head = s.span(f["start"], min(f["start"] + 12, f["end"])) if f else ""
                q = re.search(r"\b(\w+_id)\s*:[^=\n]*=\s*(?:Query|Body|Form)\(", head)
                if q:
                    out.append(place("object_access", s, f["start"], [f"write route takes {q.group(1)} from the request: {s.line(n).strip()[:120]}"]))
    for ep in (ctx.inventory or {}).get("entry_points") or []:
        name = str(ep.get("name") or "")
        if ep.get("kind") != "http" or not ID_ROUTE.search(name):
            continue
        s = ctx.src(str(ep.get("file") or ""))
        if s is None:
            continue
        out.append(place("object_access", s, int(ep.get("line") or 1), [f"route {name} acts on an object named in the request"
                                                                        + (f"; handler {ep.get('symbol')}" if ep.get("symbol") else "")]))
    return out


def find_token(ctx) -> list[dict]:
    out, files = [], set()
    for s in ctx.sources():
        for n, m in s.finditer(JWT):
            if s.rel in files:
                break
            body, start = s.body(n)
            reads = bool(DB_READ.search(body[body.find(s.line(n)):] if s.line(n) in body else body))
            files.add(s.rel)
            out.append(place("token_trust", s, n, [f"token checked: {s.line(n).strip()[:140]}",
                                                   "a database read follows in the same function" if reads else "no database read in the same function"]))
    return out


def find_ip(ctx) -> list[dict]:
    out = []
    for s in ctx.sources():
        for n, m in s.finditer(CLIENT_IP):
            out.append(place("client_ip", s, n, [f"client address derived: {s.line(n).strip()[:160]}"]))
    return out
