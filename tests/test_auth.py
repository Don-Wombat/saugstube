from saugstube import auth


def test_hash_and_verify():
    h = auth.hash_password("ein sehr langes passwort")
    assert "$" not in h   # .env wird von compose interpoliert
    assert auth.verify_password("ein sehr langes passwort", h)
    assert not auth.verify_password("falsch", h)
    assert not auth.verify_password("x" * 300, h)
    assert not auth.verify_password("egal", "kaputt")


def test_token_bound_to_hash_and_age():
    tok = auth.make_token("geheim", "hash1", now=1000)
    assert auth.check_token(tok, "geheim", "hash1", now=1000 + 60)
    assert not auth.check_token(tok, "geheim", "hash2", now=1000)      # Passwortwechsel meldet ab
    assert not auth.check_token(tok, "anders", "hash1", now=1000)
    assert not auth.check_token(tok, "geheim", "hash1", now=1000 + auth.SESSION_MAX_AGE + 1)
    assert not auth.check_token("murks", "geheim", "hash1")


def test_safe_next():
    assert auth.safe_next("/songs?x=1") == "/songs?x=1"
    for bad in ("//evil.example", "https://evil.example", "/\t/evil", "\\evil", "/login", None, ""):
        assert auth.safe_next(bad) == "/"


def test_throttle():
    t = auth.LoginThrottle(free=2)
    for _ in range(2):
        t.record_failure("1.2.3.4", now=100)
    assert t.retry_after("1.2.3.4", now=100) == 30
    assert t.retry_after("5.6.7.8", now=100) == 0
    assert t.retry_after("1.2.3.4", now=131) == 0
    t.record_success("1.2.3.4")
    assert t.failures("1.2.3.4") == 0
