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
