import hashlib
import hmac

from ibid import calltoken

SECRET = "s3cret"
NOW = 1_790_000_000
WEEK = 7 * 24 * 3600


def test_calltoken_roundtrip() -> None:
    token = calltoken.issue(SECRET, 42, NOW)
    nid, expires, sig = token.split(".")
    assert (nid, int(expires)) == ("42", NOW + WEEK)
    want = hmac.new(SECRET.encode(), f"42.{NOW + WEEK}".encode(), hashlib.sha256).hexdigest()[:32]
    assert sig == want
    assert calltoken.verify(SECRET, token, NOW) == 42
    assert calltoken.verify(SECRET, token, NOW + WEEK - 1) == 42
    short = calltoken.issue(SECRET, 7, NOW, ttl_s=60)
    assert calltoken.verify(SECRET, short, NOW + 59) == 7


def test_calltoken_rejects_tampered_and_expired() -> None:
    token = calltoken.issue(SECRET, 42, NOW)
    nid, expires, sig = token.split(".")
    assert calltoken.verify("other", token, NOW) is None
    assert calltoken.verify(SECRET, f"43.{expires}.{sig}", NOW) is None
    assert calltoken.verify(SECRET, f"{nid}.{int(expires) + 1}.{sig}", NOW) is None
    assert calltoken.verify(SECRET, f"{nid}.{expires}.{sig[:-1]}0" if sig[-1] != "0" else f"{nid}.{expires}.{sig[:-1]}1", NOW) is None
    assert calltoken.verify(SECRET, f"0{nid}.{expires}.{sig}", NOW) is None
    assert calltoken.verify(SECRET, token, NOW + WEEK) is None
    assert calltoken.verify(SECRET, token, NOW + WEEK + 1) is None
    for bad in ("", "42", "42.1", "a.b.c", f"42.{expires}.{sig}.x", f"４２.{expires}.{sig}", f"42.{expires}.ü" * 2, None, 42):
        assert calltoken.verify(SECRET, bad, NOW) is None  # type: ignore[arg-type]


def test_derive_key_is_hmac_of_init_secret() -> None:
    want = hmac.new(b"init-secret", b"ibid_call", hashlib.sha256).hexdigest()
    assert calltoken.derive_key("init-secret") == want
    assert calltoken.derive_key("init-secret") != calltoken.derive_key("other")
    token = calltoken.issue(calltoken.derive_key("init-secret"), 5, NOW)
    assert calltoken.verify("init-secret", token, NOW) is None
    assert calltoken.verify(calltoken.derive_key("init-secret"), token, NOW) == 5


def test_calltoken_read_keeps_signed_but_expired_tokens() -> None:
    token = calltoken.issue(SECRET, 42, NOW, ttl_s=60)
    assert calltoken.read(SECRET, token) == calltoken.Token(narrator_id=42, expires=NOW + 60)
    assert calltoken.verify(SECRET, token, NOW + 60) is None
    assert calltoken.read("other", token) is None
    assert calltoken.read(SECRET, token + "0") is None
    assert calltoken.read(SECRET, None) is None  # type: ignore[arg-type]


def test_calltoken_ref_is_a_digest_not_the_token() -> None:
    token = calltoken.issue(SECRET, 42, NOW)
    ref = calltoken.ref(token)
    assert ref == hashlib.sha256(token.encode()).hexdigest()
    assert token not in ref
