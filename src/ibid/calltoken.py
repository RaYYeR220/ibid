import hashlib
import hmac
import re

DEFAULT_TTL_S = 7 * 24 * 3600
SIG_HEX = 32
_TOKEN = re.compile(r"([0-9]{1,18})\.([0-9]{1,18})\.([0-9a-f]{32})")


def _sig(secret: str, payload: str) -> str:
    return hmac.new(secret.encode("utf-8"), payload.encode("ascii"), hashlib.sha256).hexdigest()[:SIG_HEX]


def issue(secret: str, narrator_id: int, now: int, ttl_s: int = DEFAULT_TTL_S) -> str:
    """Signed narrator identity for a call Ibid places or a browser session it opens."""
    payload = f"{int(narrator_id)}.{int(now) + int(ttl_s)}"
    return f"{payload}.{_sig(secret, payload)}"


def verify(secret: str, token: str, now: int) -> int | None:
    if not isinstance(token, str):
        return None
    m = _TOKEN.fullmatch(token)
    if m is None:
        return None
    narrator, expires, sig = m.groups()
    if not hmac.compare_digest(_sig(secret, f"{narrator}.{expires}").encode("ascii"), sig.encode("ascii")):
        return None
    if int(now) >= int(expires):
        return None
    return int(narrator)
