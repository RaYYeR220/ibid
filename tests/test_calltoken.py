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


def test_derive_key_labels_separate_keys() -> None:
    init = "init-secret"
    token_key = calltoken.derive_key(init)
    assert token_key == calltoken.derive_key(init, calltoken.KEY_LABEL)
    webhook = calltoken.derive_key(init, calltoken.WEBHOOK_LABEL)
    assert calltoken.WEBHOOK_LABEL == b"el-init"
    assert webhook == hmac.new(init.encode(), b"el-init", hashlib.sha256).hexdigest()
    assert len({init, token_key, webhook}) == 3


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


def test_guest_token_roundtrip_and_expiry() -> None:
    token = calltoken.issue_guest(SECRET, NOW)
    prefix, nonce, expires, sig = token.split(".")
    assert prefix == "g" and len(nonce) == 32 and int(expires) == NOW + calltoken.GUEST_TTL_S
    want = hmac.new(SECRET.encode(), f"g.{nonce}.{expires}".encode(), hashlib.sha256).hexdigest()[:32]
    assert sig == want
    assert calltoken.verify_guest(SECRET, token, NOW) == nonce
    assert calltoken.verify_guest(SECRET, token, NOW + calltoken.GUEST_TTL_S - 1) == nonce
    assert calltoken.verify_guest(SECRET, token, NOW + calltoken.GUEST_TTL_S) is None
    assert calltoken.verify_guest("other", token, NOW) is None
    assert calltoken.verify_guest(SECRET, f"g.{nonce}.{int(expires) + 1}.{sig}", NOW) is None
    assert calltoken.read_guest(SECRET, token) == calltoken.GuestToken(nonce=nonce, expires=int(expires))
    assert calltoken.issue_guest(SECRET, NOW) != token
    short = calltoken.issue_guest(SECRET, NOW, ttl_s=60)
    assert calltoken.verify_guest(SECRET, short, NOW + 60) is None
    for bad in ("", "g", "g.x.1.y", token + ".x", token.upper(), None, 7):
        assert calltoken.verify_guest(SECRET, bad, NOW) is None  # type: ignore[arg-type]


def test_guest_and_narrator_tokens_not_interchangeable() -> None:
    guest = calltoken.issue_guest(SECRET, NOW)
    narrator = calltoken.issue(SECRET, 42, NOW)
    assert calltoken.verify(SECRET, guest, NOW) is None
    assert calltoken.read(SECRET, guest) is None
    assert calltoken.verify_guest(SECRET, narrator, NOW) is None
    assert calltoken.read_guest(SECRET, narrator) is None
    nid, expires, sig = narrator.split(".")
    nonce = nid.rjust(32, "0")
    assert calltoken.verify_guest(SECRET, f"g.{nonce}.{expires}.{sig}", NOW) is None
    _, g_nonce, g_expires, g_sig = guest.split(".")
    assert calltoken.verify(SECRET, f"{int(g_nonce, 16) % 10**18}.{g_expires}.{g_sig}", NOW) is None
