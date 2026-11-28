"""
auth.py — prijava, registracija in odobritev uporabnikov

The whole dashboard is behind a login. Anyone can register, but a new account is
"pending" and cannot log in until an admin approves it, so before approval a
visitor sees nothing but the login page. Every /api route needs an approved
session; /api/admin/* needs an admin. Approved users who aren't admins can only
read (the owner's choice, 2026-11-28): any request other than GET/HEAD is
refused for them, except changing their own password and settings.

  - Passwords: scrypt (n=2^15, r=8, p=1) with a random salt, compared in constant time.
  - Sessions: a random token in an HttpOnly, SameSite=Lax cookie (Secure over HTTPS).
    Only its SHA-256 is stored, so a copy of the database alone logs nobody in.
    SESSION_DAYS long, renewed while in use.
  - Guessing: failed logins are counted per client IP and per username, registrations
    per IP, and pending accounts are capped.
  - Users, sessions and each user's settings live in SQLite (USERS_DB, not in git).

install(app) adds the gate (an HTTP middleware) and the /auth and /api/admin routes.
Run as a script on the server for the first admin and for maintenance:
    python auth.py list
    python auth.py approve NAME [--admin]
    python auth.py disable NAME | delete NAME
    python auth.py password NAME          (asks for the new password)
    python auth.py token NAME [MINUTES]   (a short session for checks after a deploy)
"""
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import sys
import threading
import time
from datetime import datetime, timedelta, timezone

USERS_DB      = os.environ.get("OGM_USERS_DB", "users.db")
LOGIN_PAGE    = "login.html"
COOKIE        = "ogm_session"
SESSION_DAYS  = 30
RENEW_EVERY   = timedelta(hours=12)      # last_seen and the expiry move forward at most this often
USERNAME_RE   = re.compile(r"^[A-Za-z0-9_.-]{3,32}$")
MIN_PASSWORD  = 10
MAX_PASSWORD  = 200
SCRYPT_N, SCRYPT_R, SCRYPT_P = 2 ** 15, 8, 1
SCRYPT_MAXMEM = 64 * 1024 * 1024
MAX_PENDING   = 100                      # registrations waiting for approval, all together
IP_FAILS      = (10, 15 * 60)            # failed logins per client IP within the window (s)
USER_FAILS    = (5, 15 * 60)             # failed logins per username within the window
IP_REGISTER   = (5, 60 * 60)             # registrations per client IP within the window
PUBLIC_PATHS  = {"/auth/login", "/auth/register", "/auth/logout", "/logo.png", "/favicon.ico"}
PAGE_PATHS    = {"/", "/dashboard"}
SAFE_METHODS  = {"GET", "HEAD"}
SELF_SERVICE  = {"/auth/password", "/auth/settings"}   # all a read-only user may change: their own account

# Trading settings (options trade ideas): the money set aside for options, the
# most the user is prepared to lose of it, and the most one trade may cost (the
# owner's choice on 2026-11-29: 3,000 €, above the loss limit; the page warns).
DEFAULT_SETTINGS = {"budget_eur": 5000, "max_loss_eur": 2000, "max_trade_eur": 3000}

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id          INTEGER PRIMARY KEY,
    username    TEXT NOT NULL UNIQUE COLLATE NOCASE,
    pw_hash     TEXT NOT NULL,
    status      TEXT NOT NULL DEFAULT 'pending',   -- pending | approved | disabled
    is_admin    INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT NOT NULL,
    approved_at TEXT,
    approved_by TEXT,
    last_login  TEXT,
    settings    TEXT                               -- JSON, see DEFAULT_SETTINGS
);
CREATE TABLE IF NOT EXISTS sessions (
    token_hash  TEXT PRIMARY KEY,                  -- SHA-256 of the cookie's token
    user_id     INTEGER NOT NULL,
    created_at  TEXT NOT NULL,
    expires_at  TEXT NOT NULL,
    last_seen   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS sessions_user ON sessions(user_id);
"""

_init_lock = threading.Lock()
_ready_for: str | None = None


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(t: datetime) -> str:
    return t.isoformat(timespec="seconds")


def _db() -> sqlite3.Connection:
    """A fresh connection per call (requests run on many threads); the schema is
    created on the first one."""
    global _ready_for
    db = sqlite3.connect(USERS_DB, timeout=10)
    db.row_factory = sqlite3.Row
    if _ready_for != USERS_DB:
        with _init_lock:
            if _ready_for != USERS_DB:
                db.execute("PRAGMA journal_mode=WAL")
                db.executescript(SCHEMA)
                _ready_for = USERS_DB
    return db


# ═══════════════════════════════════════════════════════════════════════════════
# PASSWORDS
# ═══════════════════════════════════════════════════════════════════════════════

def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(password.encode(), salt=salt, n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P,
                        maxmem=SCRYPT_MAXMEM, dklen=32)
    return f"scrypt${SCRYPT_N}${SCRYPT_R}${SCRYPT_P}${salt.hex()}${dk.hex()}"


def check_password(password: str, stored: str) -> bool:
    try:
        algo, n, r, p, salt, dk = stored.split("$")
        if algo != "scrypt":
            return False
        got = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=int(n), r=int(r),
                             p=int(p), maxmem=SCRYPT_MAXMEM, dklen=len(dk) // 2)
        return hmac.compare_digest(got, bytes.fromhex(dk))
    except (ValueError, TypeError):
        return False


_dummy_hash: str | None = None


def _waste_time(password: str) -> None:
    """Same work as a real check, so the response time doesn't tell whether a
    username exists."""
    global _dummy_hash
    if _dummy_hash is None:
        _dummy_hash = hash_password(secrets.token_hex(8))
    check_password(password, _dummy_hash)


def password_problem(password: str) -> str | None:
    if not isinstance(password, str) or len(password) < MIN_PASSWORD:
        return f"Geslo mora imeti vsaj {MIN_PASSWORD} znakov."
    if len(password) > MAX_PASSWORD:
        return f"Geslo je predolgo (največ {MAX_PASSWORD} znakov)."
    return None


def username_problem(username: str) -> str | None:
    if not isinstance(username, str) or not USERNAME_RE.match(username):
        return "Uporabniško ime: 3–32 znakov, le črke brez šumnikov, številke ter _ . -"
    return None


# ═══════════════════════════════════════════════════════════════════════════════
# GUESSING LIMITS (in memory: a restart clears them, which is fine)
# ═══════════════════════════════════════════════════════════════════════════════

_hits: dict[str, list[float]] = {}
_hits_lock = threading.Lock()


def _recent(key: str, window: float) -> int:
    cutoff = time.monotonic() - window
    with _hits_lock:
        times = [t for t in _hits.get(key, []) if t > cutoff]
        if times:
            _hits[key] = times
        else:
            _hits.pop(key, None)
        return len(times)


def _note(key: str) -> None:
    with _hits_lock:
        _hits.setdefault(key, []).append(time.monotonic())


def _forget(key: str) -> None:
    with _hits_lock:
        _hits.pop(key, None)


# ═══════════════════════════════════════════════════════════════════════════════
# USERS
# ═══════════════════════════════════════════════════════════════════════════════

def _public(row: sqlite3.Row) -> dict:
    return {"id": row["id"], "username": row["username"], "status": row["status"],
            "is_admin": bool(row["is_admin"]), "created_at": row["created_at"],
            "approved_at": row["approved_at"], "approved_by": row["approved_by"],
            "last_login": row["last_login"]}


def settings_of(row) -> dict:
    out = dict(DEFAULT_SETTINGS)
    try:
        out.update(json.loads(row["settings"] or "{}"))
    except (ValueError, TypeError, KeyError, IndexError):
        pass
    return out


def register(username: str, password: str) -> tuple[bool, str]:
    username = (username or "").strip()
    problem = username_problem(username) or password_problem(password)
    if problem:
        return False, problem
    db = _db()
    try:
        pending = db.execute("SELECT count(*) FROM users WHERE status = 'pending'").fetchone()[0]
        if pending >= MAX_PENDING:
            return False, "Trenutno ni mogoče sprejeti novih registracij. Poskusi kasneje."
        if db.execute("SELECT 1 FROM users WHERE username = ?", (username,)).fetchone():
            return False, "To uporabniško ime je že zasedeno."
        with db:
            db.execute("INSERT INTO users (username, pw_hash, status, created_at) VALUES (?, ?, 'pending', ?)",
                       (username, hash_password(password), _iso(_now())))
    except sqlite3.IntegrityError:
        return False, "To uporabniško ime je že zasedeno."
    finally:
        db.close()
    print(f"[AUTH] New registration waiting for approval: {username}")
    return True, "Registracija je uspela. Ko skrbnik odobri tvoj račun, se lahko prijaviš."


def find_user(username: str) -> dict | None:
    db = _db()
    try:
        row = db.execute("SELECT * FROM users WHERE username = ?", ((username or "").strip(),)).fetchone()
        return dict(row) if row else None
    finally:
        db.close()


def list_users() -> list[dict]:
    db = _db()
    try:
        rows = db.execute("SELECT * FROM users ORDER BY status = 'pending' DESC, created_at DESC").fetchall()
        return [_public(r) for r in rows]
    finally:
        db.close()


def set_status(user_id: int, status: str, by: str) -> bool:
    if status not in ("approved", "disabled"):
        raise ValueError(status)
    db = _db()
    try:
        with db:
            if status == "approved":
                cur = db.execute("UPDATE users SET status = 'approved', approved_at = ?, approved_by = ? "
                                 "WHERE id = ?", (_iso(_now()), by, user_id))
            else:
                cur = db.execute("UPDATE users SET status = ? WHERE id = ?", (status, user_id))
                db.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
        return cur.rowcount == 1
    finally:
        db.close()


def set_admin(user_id: int, admin: bool) -> None:
    db = _db()
    try:
        with db:
            db.execute("UPDATE users SET is_admin = ? WHERE id = ?", (int(admin), user_id))
    finally:
        db.close()


def delete_user(user_id: int) -> bool:
    db = _db()
    try:
        with db:
            db.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
            cur = db.execute("DELETE FROM users WHERE id = ?", (user_id,))
        return cur.rowcount == 1
    finally:
        db.close()


def set_password(user_id: int, password: str, keep_token: str | None = None) -> None:
    """New password; every session of the user ends except keep_token's."""
    keep = hashlib.sha256(keep_token.encode()).hexdigest() if keep_token else ""
    db = _db()
    try:
        with db:
            db.execute("UPDATE users SET pw_hash = ? WHERE id = ?", (hash_password(password), user_id))
            db.execute("DELETE FROM sessions WHERE user_id = ? AND token_hash != ?", (user_id, keep))
    finally:
        db.close()


def save_settings(user_id: int, settings: dict) -> None:
    db = _db()
    try:
        with db:
            db.execute("UPDATE users SET settings = ? WHERE id = ?", (json.dumps(settings), user_id))
    finally:
        db.close()


# ═══════════════════════════════════════════════════════════════════════════════
# SESSIONS
# ═══════════════════════════════════════════════════════════════════════════════

def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def create_session(user_id: int, minutes: int | None = None) -> str:
    token = secrets.token_urlsafe(32)
    now = _now()
    expires = now + (timedelta(minutes=minutes) if minutes else timedelta(days=SESSION_DAYS))
    db = _db()
    try:
        with db:
            db.execute("DELETE FROM sessions WHERE expires_at < ?", (_iso(now),))
            db.execute("INSERT INTO sessions (token_hash, user_id, created_at, expires_at, last_seen) "
                       "VALUES (?, ?, ?, ?, ?)", (_token_hash(token), user_id, _iso(now), _iso(expires), _iso(now)))
    finally:
        db.close()
    return token


def session_user(token: str | None) -> dict | None:
    """The approved user behind a session token, or None. Renews a long session
    that is in use (a short one from `token` stays short)."""
    if not token or len(token) > 200:
        return None
    th = _token_hash(token)
    now = _now()
    db = _db()
    try:
        row = db.execute("SELECT s.expires_at, s.last_seen, s.created_at, u.* FROM sessions s "
                         "JOIN users u ON u.id = s.user_id WHERE s.token_hash = ?", (th,)).fetchone()
        if row is None:
            return None
        if datetime.fromisoformat(row["expires_at"]) < now:
            with db:
                db.execute("DELETE FROM sessions WHERE token_hash = ?", (th,))
            return None
        if row["status"] != "approved":
            return None
        if now - datetime.fromisoformat(row["last_seen"]) > RENEW_EVERY:
            long_lived = (datetime.fromisoformat(row["expires_at"])
                          - datetime.fromisoformat(row["created_at"])) > timedelta(days=1)
            expires = _iso(now + timedelta(days=SESSION_DAYS)) if long_lived else row["expires_at"]
            with db:
                db.execute("UPDATE sessions SET last_seen = ?, expires_at = ? WHERE token_hash = ?",
                           (_iso(now), expires, th))
        user = {"id": row["id"], "username": row["username"], "is_admin": bool(row["is_admin"]),
                "settings": settings_of(row)}
        return user
    finally:
        db.close()


def end_session(token: str | None) -> None:
    if not token:
        return
    db = _db()
    try:
        with db:
            db.execute("DELETE FROM sessions WHERE token_hash = ?", (_token_hash(token),))
    finally:
        db.close()


def login(username: str, password: str, client: str) -> tuple[dict | None, str, int]:
    """(user, message, http status). Counts failures per client and per username."""
    username = (username or "").strip()
    ip_key, user_key = f"ip:{client}", f"user:{username.lower()}"
    if _recent(ip_key, IP_FAILS[1]) >= IP_FAILS[0] or _recent(user_key, USER_FAILS[1]) >= USER_FAILS[0]:
        return None, "Preveč neuspešnih poskusov. Poskusi znova čez 15 minut.", 429
    if not isinstance(password, str) or not username or len(password) > MAX_PASSWORD:
        return None, "Napačno uporabniško ime ali geslo.", 401
    user = find_user(username)
    if user is None:
        _waste_time(password)
        ok = False
    else:
        ok = check_password(password, user["pw_hash"])
    if not ok:
        _note(ip_key)
        _note(user_key)
        return None, "Napačno uporabniško ime ali geslo.", 401
    _forget(user_key)
    if user["status"] == "pending":
        return None, "Tvoj račun še čaka na odobritev skrbnika.", 403
    if user["status"] != "approved":
        return None, "Ta račun je onemogočen.", 403
    db = _db()
    try:
        with db:
            db.execute("UPDATE users SET last_login = ? WHERE id = ?", (_iso(_now()), user["id"]))
    finally:
        db.close()
    return user, "", 200


# ═══════════════════════════════════════════════════════════════════════════════
# FASTAPI: the gate and the routes
# ═══════════════════════════════════════════════════════════════════════════════

def client_ip(request) -> str:
    # The app listens on 127.0.0.1 behind the Cloudflare tunnel, so the peer is
    # always cloudflared; Cloudflare puts the visitor's address in this header.
    return request.headers.get("cf-connecting-ip") or (request.client.host if request.client else "?")


def _is_https(request) -> bool:
    return (request.url.scheme == "https"
            or request.headers.get("x-forwarded-proto", "").lower() == "https"
            or '"https"' in request.headers.get("cf-visitor", ""))


def install(app, login_page: str = LOGIN_PAGE) -> None:
    """Put the whole app behind the login (see the module docstring)."""
    from fastapi import Request
    from fastapi.responses import FileResponse, JSONResponse
    from pydantic import BaseModel
    from starlette.concurrency import run_in_threadpool

    no_cache = {"Cache-Control": "no-cache, no-store, must-revalidate", "Pragma": "no-cache", "Expires": "0"}

    @app.middleware("http")
    async def auth_gate(request: Request, call_next):
        path = request.url.path
        if path in PUBLIC_PATHS:
            return await call_next(request)
        user = await run_in_threadpool(session_user, request.cookies.get(COOKIE))
        if user is None:
            if path in PAGE_PATHS and request.method in ("GET", "HEAD"):
                return FileResponse(login_page, media_type="text/html", headers=no_cache)
            return JSONResponse({"detail": "Prijava je potrebna."}, status_code=401)
        if path.startswith("/api/admin/") and not user["is_admin"]:
            return JSONResponse({"detail": "Samo za skrbnika."}, status_code=403)
        if request.method not in SAFE_METHODS and not user["is_admin"] and path not in SELF_SERVICE:
            return JSONResponse({"detail": "Tvoj račun je samo za branje: spreminjati sme le skrbnik."},
                                status_code=403)
        request.state.user = user
        return await call_next(request)

    class Credentials(BaseModel):
        username: str = ""
        password: str = ""

    class PasswordChange(BaseModel):
        old: str = ""
        new: str = ""

    class Settings(BaseModel):
        budget_eur: float
        max_loss_eur: float
        max_trade_eur: float | None = None     # left out: keeps the user's current value

    def _set_cookie(resp, request, token: str | None):
        if token is None:
            resp.delete_cookie(COOKIE, path="/")
        else:
            resp.set_cookie(COOKIE, token, max_age=SESSION_DAYS * 86400, path="/", httponly=True,
                            samesite="lax", secure=_is_https(request))

    @app.post("/auth/login")
    def auth_login(body: Credentials, request: Request):
        user, msg, code = login(body.username, body.password, client_ip(request))
        if user is None:
            return JSONResponse({"ok": False, "detail": msg}, status_code=code)
        resp = JSONResponse({"ok": True})
        _set_cookie(resp, request, create_session(user["id"]))
        return resp

    @app.post("/auth/register")
    def auth_register(body: Credentials, request: Request):
        key = f"reg:{client_ip(request)}"
        if _recent(key, IP_REGISTER[1]) >= IP_REGISTER[0]:
            return JSONResponse({"ok": False, "detail": "Preveč registracij z tega naslova. Poskusi kasneje."},
                                status_code=429)
        ok, msg = register(body.username, body.password)
        if ok:
            _note(key)
        return JSONResponse({"ok": ok, "detail": msg}, status_code=200 if ok else 400)

    @app.post("/auth/logout")
    def auth_logout(request: Request):
        end_session(request.cookies.get(COOKIE))
        resp = JSONResponse({"ok": True})
        _set_cookie(resp, request, None)
        return resp

    @app.get("/auth/me")
    def auth_me(request: Request):
        u = request.state.user
        out = {"username": u["username"], "is_admin": u["is_admin"], "settings": u["settings"],
               "defaults": DEFAULT_SETTINGS}
        if u["is_admin"]:
            out["pending"] = sum(1 for x in list_users() if x["status"] == "pending")
        return out

    @app.post("/auth/password")
    def auth_password(body: PasswordChange, request: Request):
        u = request.state.user
        row = find_user(u["username"])
        if row is None or not check_password(body.old, row["pw_hash"]):
            return JSONResponse({"ok": False, "detail": "Trenutno geslo ni pravilno."}, status_code=400)
        problem = password_problem(body.new)
        if problem:
            return JSONResponse({"ok": False, "detail": problem}, status_code=400)
        set_password(u["id"], body.new, keep_token=request.cookies.get(COOKIE))
        return {"ok": True, "detail": "Geslo je spremenjeno. Druge prijave so odjavljene."}

    @app.post("/auth/settings")
    def auth_settings(body: Settings, request: Request):
        if not 100 <= body.budget_eur <= 10_000_000:
            return JSONResponse({"ok": False, "detail": "Proračun mora biti med 100 € in 10 milijoni €."},
                                status_code=400)
        if not 10 <= body.max_loss_eur <= body.budget_eur:
            return JSONResponse({"ok": False, "detail": "Največja izguba mora biti med 10 € in proračunom."},
                                status_code=400)
        max_trade = body.max_trade_eur
        if max_trade is None:
            max_trade = request.state.user["settings"].get("max_trade_eur") or DEFAULT_SETTINGS["max_trade_eur"]
        if not 10 <= max_trade <= body.budget_eur:
            return JSONResponse({"ok": False, "detail": "Največ na en posel mora biti med 10 € in proračunom."},
                                status_code=400)
        s = {"budget_eur": round(body.budget_eur, 2), "max_loss_eur": round(body.max_loss_eur, 2),
             "max_trade_eur": round(max_trade, 2)}
        save_settings(request.state.user["id"], s)
        return {"ok": True, "settings": s}

    @app.get("/api/admin/users")
    def admin_users():
        return {"users": list_users()}

    def _target(request: Request, user_id: int):
        me = request.state.user
        if user_id == me["id"]:
            return None, JSONResponse({"ok": False, "detail": "Svojega računa ne moreš spremeniti tukaj."},
                                      status_code=400)
        return me, None

    @app.post("/api/admin/users/{user_id}/approve")
    def admin_approve(user_id: int, request: Request):
        me, err = _target(request, user_id)
        if err:
            return err
        ok = set_status(user_id, "approved", me["username"])
        return {"ok": ok}

    @app.post("/api/admin/users/{user_id}/disable")
    def admin_disable(user_id: int, request: Request):
        me, err = _target(request, user_id)
        if err:
            return err
        return {"ok": set_status(user_id, "disabled", me["username"])}

    @app.post("/api/admin/users/{user_id}/delete")
    def admin_delete(user_id: int, request: Request):
        me, err = _target(request, user_id)
        if err:
            return err
        return {"ok": delete_user(user_id)}


# ═══════════════════════════════════════════════════════════════════════════════
# COMMAND LINE (on the server: sudo -u ogm /srv/ogm/venv/bin/python auth.py ...)
# ═══════════════════════════════════════════════════════════════════════════════

def _cli(argv: list[str]) -> int:
    if not argv or argv[0] not in ("list", "approve", "disable", "delete", "password", "token"):
        print(__doc__)
        return 2
    cmd, args = argv[0], argv[1:]
    if cmd == "list":
        for u in list_users():
            print(f"{u['id']:>4}  {u['username']:<24} {u['status']:<9} {'admin' if u['is_admin'] else '':<6}"
                  f" registered {u['created_at']}  last login {u['last_login'] or '-'}")
        return 0
    if not args:
        print(f"usage: python auth.py {cmd} NAME")
        return 2
    user = find_user(args[0])
    if user is None:
        print(f"No user named {args[0]!r}.")
        return 1
    if cmd == "approve":
        set_status(user["id"], "approved", "cli")
        if "--admin" in args:
            set_admin(user["id"], True)
        print(f"{user['username']}: approved{' as admin' if '--admin' in args else ''}.")
    elif cmd == "disable":
        set_status(user["id"], "disabled", "cli")
        print(f"{user['username']}: disabled, sessions ended.")
    elif cmd == "delete":
        delete_user(user["id"])
        print(f"{user['username']}: deleted.")
    elif cmd == "password":
        import getpass
        pw = getpass.getpass("New password: ")
        if getpass.getpass("Again: ") != pw:
            print("The two entries differ; nothing changed.")
            return 1
        problem = password_problem(pw)
        if problem:
            print(problem)
            return 1
        set_password(user["id"], pw)
        print(f"{user['username']}: password changed, all sessions ended.")
    elif cmd == "token":
        minutes = int(args[1]) if len(args) > 1 and args[1].isdigit() else 10
        if user["status"] != "approved":
            print(f"{user['username']} is not approved.")
            return 1
        print(create_session(user["id"], minutes=minutes))
    return 0


if __name__ == "__main__":
    sys.exit(_cli(sys.argv[1:]))
