import hashlib
import hmac
import re
import secrets
from dataclasses import dataclass

DEFAULT_TTL_S = 7 * 24 * 3600
SIG_HEX = 32
KEY_LABEL = b"ibid_call"
WEBHOOK_LABEL = b"el-init"
_TOKEN = re.compile(r"([0-9]{1,18})\.([0-9]{1,18})\.([0-9a-f]{32})")


@dataclass(frozen=True)
class Token:
    narrator_id: int
    expires: int


def derive_key(init_secret: str, label: bytes = KEY_LABEL) -> str:
    """A subkey of the init secret for one purpose: KEY_LABEL signs call tokens, WEBHOOK_LABEL is the bearer
    ElevenLabs sends to the init webhook. The init secret itself never leaves the Sprite."""
    return hmac.new(init_secret.encode("utf-8"), label, hashlib.sha256).hexdigest()


def _sig(secret: str, payload: str) -> str:
    return hmac.new(secret.encode("utf-8"), payload.encode("ascii"), hashlib.sha256).hexdigest()[:SIG_HEX]


def issue(secret: str, narrator_id: int, now: int, ttl_s: int = DEFAULT_TTL_S) -> str:
    """Signed narrator identity for a call Ibid places or a browser session it opens."""
    payload = f"{int(narrator_id)}.{int(now) + int(ttl_s)}"
    return f"{payload}.{_sig(secret, payload)}"


def read(secret: str, token: str) -> Token | None:
    """The token's contents when Ibid signed it, expired or not; None for anything else."""
    if not isinstance(token, str):
        return None
    m = _TOKEN.fullmatch(token)
    if m is None:
        return None
    narrator, expires, sig = m.groups()
    if not hmac.compare_digest(_sig(secret, f"{narrator}.{expires}").encode("ascii"), sig.encode("ascii")):
        return None
    return Token(narrator_id=int(narrator), expires=int(expires))


def verify(secret: str, token: str, now: int) -> int | None:
    signed = read(secret, token)
    if signed is None or int(now) >= signed.expires:
        return None
    return signed.narrator_id


def ref(token: str) -> str:
    """A stable name for the call that does not reveal the token (the token is a bearer credential)."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()



GUEST_PREFIX = "g"
GUEST_TTL_S = 4 * 3600
_GUEST = re.compile(r"g\.([0-9a-f]{32})\.([0-9]{1,18})\.([0-9a-f]{32})")


@dataclass(frozen=True)
class GuestToken:
    nonce: str
    expires: int


def issue_guest(key: str, now: int, ttl_s: int = GUEST_TTL_S) -> str:
    """A token for one guest session: random 128-bit nonce, expiry, signature over "g.<nonce>.<expires>".

    The "g." prefix keeps guest and narrator tokens apart: neither parser accepts the other's form."""
    payload = f"{GUEST_PREFIX}.{secrets.token_hex(16)}.{int(now) + int(ttl_s)}"
    return f"{payload}.{_sig(key, payload)}"


def read_guest(key: str, token: str) -> GuestToken | None:
    """The guest token's contents when Ibid signed it, expired or not."""
    if not isinstance(token, str):
        return None
    m = _GUEST.fullmatch(token)
    if m is None:
        return None
    nonce, expires, sig = m.groups()
    if not hmac.compare_digest(_sig(key, f"{GUEST_PREFIX}.{nonce}.{expires}").encode("ascii"), sig.encode("ascii")):
        return None
    return GuestToken(nonce=nonce, expires=int(expires))


def verify_guest(key: str, token: str, now: int) -> str | None:
    """The session nonce of a valid, unexpired guest token."""
    signed = read_guest(key, token)
    if signed is None or int(now) >= signed.expires:
        return None
    return signed.nonce
