"""Opaque sessions, scrypt password hashes, and per-request server-side identity."""
from dataclasses import dataclass
import hashlib
import hmac
import secrets
import time
import uuid

from fastapi import HTTPException


def digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def password_hash(value: str, salt: str | None = None) -> str:
    salt = salt or secrets.token_hex(16)
    derived = hashlib.scrypt(value.encode("utf-8"), salt=bytes.fromhex(salt), n=16384, r=8, p=1, dklen=32)
    return f"scrypt${salt}${derived.hex()}"


def check_password(value: str, encoded: str) -> bool:
    try:
        algorithm, salt, _ = encoded.split("$")
        return algorithm == "scrypt" and hmac.compare_digest(password_hash(value, salt), encoded)
    except (ValueError, UnicodeError):
        return False


DUMMY_HASH = password_hash("this-is-not-an-account-password", "01" * 16)


@dataclass(frozen=True)
class Principal:
    user_id: str
    tenant: str
    role: str
    session_hash: str


def create_user(store, username, password, role="employee", tenant="demo-company"):
    if role not in {"employee", "it_admin"} or not 12 <= len(password) <= 128:
        raise ValueError("Invalid account settings")
    user_id = uuid.uuid4().hex
    with store.connect(write=True) as conn:
        conn.execute("INSERT INTO users(id,username,password_hash,tenant,role) VALUES(?,?,?,?,?)",
                     (user_id, username, password_hash(password), tenant, role))
    return user_id


def login(store, settings, username, password, client_ip):
    now = time.time()

    keys = [digest("ip:" + client_ip), digest("user:" + username)]
    limited = False
    with store.connect(write=True) as conn:
        conn.execute("DELETE FROM login_limits WHERE expires < ?", (now,))
        conn.execute("DELETE FROM sessions WHERE expires < ?", (now,))
        for key in keys:
            conn.execute("INSERT INTO login_limits VALUES(?,1,?) ON CONFLICT(key) DO UPDATE SET count=count+1",
                         (key, now + 60))
            limited |= conn.execute("SELECT count FROM login_limits WHERE key=?", (key,)).fetchone()[0] > 10
    if limited:
        raise HTTPException(429, "login_rate_limited", headers={"Retry-After": "60"})
    with store.connect(write=True) as conn:
        row = conn.execute("SELECT * FROM users WHERE username=?", (username,)).fetchone()
        valid = check_password(password, row["password_hash"] if row else DUMMY_HASH)
        if not row or not valid or not row["active"]:
            raise HTTPException(401, "invalid_credentials")
        token, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(32)

        old = conn.execute("SELECT token_hash FROM sessions WHERE user_id=? ORDER BY expires DESC", (row["id"],)).fetchall()
        for item in old[4:]:
            conn.execute("DELETE FROM sessions WHERE token_hash=?", (item[0],))
        conn.execute("INSERT INTO sessions VALUES(?,?,?,?)", (digest(token), row["id"], digest(csrf), now + settings.session_ttl))
    return token, csrf


def authenticate(store, token, csrf=None, require_csrf=False):
    if not token or len(token) > 128:
        raise HTTPException(401, "authentication_required")
    with store.connect() as conn:
        row = conn.execute("SELECT s.*,u.tenant,u.role,u.active FROM sessions s JOIN users u ON u.id=s.user_id WHERE s.token_hash=?",
                           (digest(token),)).fetchone()
    if not row or row["expires"] <= time.time() or not row["active"]:
        raise HTTPException(401, "session_invalid")
    if require_csrf and (not csrf or len(csrf) > 128 or not hmac.compare_digest(digest(csrf), row["csrf_hash"])):
        raise HTTPException(403, "csrf_invalid")
    return Principal(row["user_id"], row["tenant"], row["role"], digest(token))


def recheck(conn, principal):
    row = conn.execute("SELECT u.role FROM sessions s JOIN users u ON u.id=s.user_id WHERE s.token_hash=? AND s.user_id=? AND u.tenant=? AND s.expires>? AND u.active=1",
                       (principal.session_hash, principal.user_id, principal.tenant, time.time())).fetchone()
    if not row:
        raise HTTPException(401, "session_invalid")
    if row["role"] != principal.role:
        raise HTTPException(403, "authorization_changed")
