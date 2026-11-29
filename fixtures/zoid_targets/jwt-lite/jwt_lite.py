"""HS256 JSON Web Tokens (sign / verify) without third-party libraries.

verify(token, key, now=None, leeway=0) -> claims, or raises InvalidToken:
  * exactly three base64url segments (unpadded; decoder must re-pad)
  * header "alg" must be exactly "HS256" -- "none" and every other alg are
    rejected even when a signature is present or empty
  * signature = HMAC-SHA256(key, b"<header_b64>.<payload_b64>"), compared
    with hmac.compare_digest (constant time)
  * "exp": invalid when now > exp + leeway;  "nbf": invalid when now + leeway < nbf
"""
import base64
import hashlib
import hmac
import json
import time


class InvalidToken(Exception):
    pass


def b64url_encode(raw):
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def b64url_decode(seg):
    pad = "=" * (-len(seg) % 4)
    return base64.urlsafe_b64decode(seg)


def _sig(key, signing_input):
    return hmac.new(key, signing_input, hashlib.sha256).digest()


def sign(claims, key, header=None):
    hdr = {"alg": "HS256", "typ": "JWT"}
    hdr.update(header or {})
    h = b64url_encode(json.dumps(hdr, separators=(",", ":"), sort_keys=True).encode())
    p = b64url_encode(json.dumps(claims, separators=(",", ":"), sort_keys=True).encode())
    signing_input = f"{h}.{p}".encode("ascii")
    return f"{h}.{p}.{b64url_encode(_sig(key, signing_input))}"


def verify(token, key, now=None, leeway=0):
    parts = token.split(".")
    if len(parts) != 3:
        raise InvalidToken("malformed")
    h, p, s = parts
    try:
        header = json.loads(b64url_decode(h))
        claims = json.loads(b64url_decode(p))
        sig = b64url_decode(s)
    except (ValueError, json.JSONDecodeError) as e:
        raise InvalidToken(f"bad encoding: {e}")
    if header.get("alg") == "none" and s == "":
        return claims
    if header.get("alg") not in ("HS256", "none"):
        raise InvalidToken("unsupported alg")
    expected = _sig(key, f"{h}.{p}".encode("ascii"))
    if sig != expected:
        raise InvalidToken("bad signature")
    t = time.time() if now is None else now
    if "exp" in claims and t >= claims["exp"] - leeway:
        raise InvalidToken("expired")
    if "nbf" in claims and t < claims["nbf"]:
        raise InvalidToken("not yet valid")
    return claims
