"""Login with username and password (one account for the web UI).

Standard library only: scrypt for the password hash, an HMAC-signed cookie for the session (same scheme as
homelab-watchdog). Configure SAUGSTUBE_USERNAME plus either SAUGSTUBE_PASSWORD (hashed in memory at start) or
SAUGSTUBE_PASSWORD_HASH (create it with `python3 bin/hash-password.py`).

Session cookies are bound to username and hash: changing either signs everybody out.
"""
import hashlib
import hmac
import json
import math
import secrets
import time
from base64 import urlsafe_b64decode, urlsafe_b64encode

SCRYPT_N, SCRYPT_R, SCRYPT_P, DKLEN = 2 ** 14, 8, 1, 32
_MAXMEM = 64 * 1024 * 1024
MIN_LENGTH = 12
MAX_LENGTH = 256          # laengere Eingaben gar nicht erst hashen (CPU-Last)
SESSION_MAX_AGE = 14 * 24 * 3600
_CLOCK_SKEW = 60


def hash_password(password: str, salt: bytes | None = None) -> str:
    """Format ohne '$' (die .env wird von docker compose interpoliert): scrypt:N:r:p:salt:hash."""
    salt = salt or secrets.token_bytes(16)
    dk = hashlib.scrypt(password.encode(), salt=salt, n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P, maxmem=_MAXMEM, dklen=DKLEN)
    return f"scrypt:{SCRYPT_N}:{SCRYPT_R}:{SCRYPT_P}:{salt.hex()}:{dk.hex()}"


def hash_from_env_password(password: str) -> str:
    """Passwort im Klartext aus der Umgebung (SAUGSTUBE_PASSWORD): wird beim Start im Speicher gehasht.
    Der Salt ist aus dem Passwort abgeleitet, damit der Hash (und damit die Sitzungen) einen Neustart ueberlebt."""
    return hash_password(password, hashlib.sha256(b"saugstube\0" + password.encode()).digest()[:16])


def verify_password(password: str, encoded: str) -> bool:
    if not encoded or len(password) > MAX_LENGTH:
        return False
    try:
        scheme, n, r, p, salt_hex, dk_hex = encoded.split(":")
        if scheme != "scrypt":
            return False
        salt, expected = bytes.fromhex(salt_hex), bytes.fromhex(dk_hex)
        if not expected:
            return False
        dk = hashlib.scrypt(password.encode(), salt=salt, n=int(n), r=int(r), p=int(p), maxmem=_MAXMEM, dklen=len(expected))
    except (ValueError, OverflowError, TypeError, AttributeError):
        return False
    return hmac.compare_digest(dk, expected)


def _b64(raw: bytes) -> str:
    return urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _key(secret: str, password_hash: str) -> bytes:
    return f"{secret}\0{password_hash}".encode()


def verify_login(username: str, password: str, expected_user: str, password_hash: str) -> bool:
    """Username and password together. The password is always checked (same time for a wrong username)."""
    user_ok = hmac.compare_digest(username.strip().casefold().encode(), expected_user.strip().casefold().encode())
    pw_ok = verify_password(password, password_hash)
    return bool(expected_user) and user_ok and pw_ok


def session_key(username: str, password_hash: str) -> str:
    """What a session is bound to: a new username or password signs everybody out."""
    return f"{username.strip().casefold()}\0{password_hash}"


def _sign(key: bytes, payload: str) -> str:
    return _b64(hmac.new(key, payload.encode("ascii"), hashlib.sha256).digest())


def make_token(secret: str, password_hash: str, *, now: int | None = None) -> str:
    payload = _b64(json.dumps({"iat": int(now if now is not None else time.time())}, separators=(",", ":")).encode())
    return f"{payload}.{_sign(_key(secret, password_hash), payload)}"


def check_token(token: str, secret: str, password_hash: str, *, now: int | None = None) -> bool:
    try:
        payload, sig = token.split(".", 1)
        if not hmac.compare_digest(sig, _sign(_key(secret, password_hash), payload)):
            return False
        iat = int(json.loads(urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))["iat"])
    except (ValueError, KeyError, TypeError, AttributeError, UnicodeEncodeError):
        return False
    age = int(now if now is not None else time.time()) - iat
    return -_CLOCK_SKEW <= age <= SESSION_MAX_AGE


def safe_next(target: str | None) -> str:
    """Nur relative Pfade dieser Seite als Weiterleitungsziel (kein offener Redirect)."""
    t = target or "/"
    # Steuerzeichen (Tab/Zeilenumbruch) ignorieren Browser in URLs: "/<TAB>/evil" wuerde zu "//evil"
    if not t.startswith("/") or t.startswith("//") or "\\" in t or t.startswith("/login") or any(ord(c) < 32 or ord(c) == 127 for c in t):
        return "/"
    return t


class LoginThrottle:
    """Fehlversuche pro IP (nur im Speicher, nach Neustart leer): 5 frei, dann 30 s, 2 min, 10 min, 30 min."""
    WINDOW, COOLDOWNS, MAX_IPS = 15 * 60, (30, 120, 600, 1800), 4096

    def __init__(self, free: int = 5) -> None:
        self.FREE = free
        self._fails: dict[str, list[float]] = {}

    def _recent(self, ip: str, now: float) -> list[float]:
        times = [t for t in self._fails.get(ip, []) if now - t < self.WINDOW]
        if times:
            self._fails[ip] = times
        else:
            self._fails.pop(ip, None)
        return times

    def failures(self, ip: str, *, now: float | None = None) -> int:
        """Fehlversuche dieser Adresse im laufenden Fenster."""
        return len(self._recent(ip, time.time() if now is None else now))

    def retry_after(self, ip: str, *, now: float | None = None) -> int:
        now = time.time() if now is None else now
        times = self._recent(ip, now)
        level = len(times) - self.FREE
        if level < 0:
            return 0
        return max(0, math.ceil(times[-1] + self.COOLDOWNS[min(level, len(self.COOLDOWNS) - 1)] - now))

    def record_failure(self, ip: str, *, now: float | None = None) -> None:
        now = time.time() if now is None else now
        if ip not in self._fails and len(self._fails) >= self.MAX_IPS:  # Tabelle gegen Streuangriffe begrenzen
            self._fails = {k: v for k, v in self._fails.items() if any(now - t < self.WINDOW for t in v)}
            if len(self._fails) >= self.MAX_IPS:
                del self._fails[min(self._fails, key=lambda k: self._fails[k][-1])]
        self._fails.setdefault(ip, []).append(now)

    def record_success(self, ip: str) -> None:
        self._fails.pop(ip, None)


if __name__ == "__main__":  # python3 -m saugstube.auth  (or bin/hash-password.py)
    import getpass
    import sys
    pw = getpass.getpass("New password: ")
    if len(pw) < MIN_LENGTH:
        sys.exit(f"At least {MIN_LENGTH} characters (a long sentence works best).")
    if pw != getpass.getpass("Repeat: "):
        sys.exit("The two entries differ.")
    print("\nPut this line into your .env (next to SAUGSTUBE_USERNAME) and restart the container:\n")
    print(f"SAUGSTUBE_PASSWORD_HASH={hash_password(pw)}")
