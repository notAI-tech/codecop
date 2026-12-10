"""AWS Signature Version 4, the standard library only: what the gateway's `bedrock` route adds on the way out.

`sign` returns the headers to set on a request (Authorization, X-Amz-Date, X-Amz-Content-Sha256 and Host). The path of
`url` must be the one sent: already percent-encoded once. The canonical path encodes it once more, as every service
but S3 expects.
"""

from __future__ import annotations

import datetime
import hashlib
import hmac
import urllib.parse

UNRESERVED = "-_.~"


def _hmac(key: bytes, text: str) -> bytes:
    return hmac.new(key, text.encode(), hashlib.sha256).digest()


def canonical_query(query: str) -> str:
    pairs = urllib.parse.parse_qsl(query, keep_blank_values=True)
    return "&".join(f"{k}={v}" for k, v in sorted((urllib.parse.quote(k, safe=UNRESERVED), urllib.parse.quote(v, safe=UNRESERVED))
                                                  for k, v in pairs))


def sign(method: str, url: str, body: bytes, *, access_key: str, secret_key: str, region: str, service: str,
         headers: dict[str, str] | None = None, now: datetime.datetime | None = None, payload_header: bool = True) -> dict[str, str]:
    """`headers`: further headers to sign (they must be sent exactly as given)."""
    u = urllib.parse.urlsplit(url)
    now = now or datetime.datetime.now(datetime.timezone.utc)
    stamp, day = now.strftime("%Y%m%dT%H%M%SZ"), now.strftime("%Y%m%d")
    payload = hashlib.sha256(body or b"").hexdigest()
    signed = {k.lower(): " ".join(str(v).split()) for k, v in (headers or {}).items()}
    signed.update({"host": u.netloc, "x-amz-date": stamp})
    if payload_header:
        signed["x-amz-content-sha256"] = payload
    names = ";".join(sorted(signed))
    canonical = "\n".join([
        method.upper(),
        urllib.parse.quote(u.path or "/", safe="/" + UNRESERVED),
        canonical_query(u.query),
        "".join(f"{k}:{signed[k]}\n" for k in sorted(signed)),
        names,
        payload,
    ])
    scope = f"{day}/{region}/{service}/aws4_request"
    to_sign = "\n".join(["AWS4-HMAC-SHA256", stamp, scope, hashlib.sha256(canonical.encode()).hexdigest()])
    key = _hmac(_hmac(_hmac(_hmac(("AWS4" + secret_key).encode(), day), region), service), "aws4_request")
    signature = hmac.new(key, to_sign.encode(), hashlib.sha256).hexdigest()
    out = {"Host": u.netloc, "X-Amz-Date": stamp,
           "Authorization": f"AWS4-HMAC-SHA256 Credential={access_key}/{scope}, SignedHeaders={names}, Signature={signature}"}
    if payload_header:
        out["X-Amz-Content-Sha256"] = payload
    return out
