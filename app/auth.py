"""Accounts and sign-in, owned by this app (no outside identity provider).

- The first account is created on the page when there is none: it is the owner. The owner adds the other
  people (members) and manages tools, MCP servers and Remote control; members have their own workspaces.
- Passwords are stored as scrypt hashes. A session is a random token in an HttpOnly cookie; the database keeps
  only its SHA-256.
- API keys (for this app's MCP server and scripts) are random tokens shown once; the database keeps the hash.
- Sign-in attempts are limited per address and per account (LOGIN_ATTEMPTS in 15 minutes).
- Writes need a JSON (or file upload) body and, when the browser sends one, a same-site Origin: a form on
  another site cannot post here.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import re
import secrets
import time
from dataclasses import dataclass

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, Field

from . import settings

DB = None  # set by create_tables

TABLES = [
    """CREATE TABLE IF NOT EXISTS users (
        id BIGSERIAL PRIMARY KEY, email TEXT NOT NULL, name TEXT NOT NULL DEFAULT '', role TEXT NOT NULL,
        password TEXT NOT NULL, created DOUBLE PRECISION NOT NULL, disabled_at DOUBLE PRECISION)""",
    "CREATE UNIQUE INDEX IF NOT EXISTS users_email ON users (lower(email))",
    """CREATE TABLE IF NOT EXISTS sessions (
        token_hash TEXT PRIMARY KEY, uid BIGINT NOT NULL, created DOUBLE PRECISION NOT NULL,
        expires DOUBLE PRECISION NOT NULL, agent TEXT NOT NULL DEFAULT '')""",
    "CREATE INDEX IF NOT EXISTS sessions_uid ON sessions (uid)",
    """CREATE TABLE IF NOT EXISTS api_keys (
        id BIGSERIAL PRIMARY KEY, uid BIGINT NOT NULL, label TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE,
        prefix TEXT NOT NULL, created DOUBLE PRECISION NOT NULL, last_used DOUBLE PRECISION,
        revoked_at DOUBLE PRECISION)""",
]


@dataclass(frozen=True)
class Identity:
    uid: int
    email: str
    name: str
    role: str  # "owner" or "member"

    @property
    def is_owner(self) -> bool:
        return self.role == "owner"


async def create_tables(db) -> None:
    global DB
    DB = db
    for statement in TABLES:
        await db.execute(statement)


async def _one(query: str, params=()) -> dict | None:
    async with DB.execute(query, params) as cur:
        row = await cur.fetchone()
    return dict(zip(row.keys(), row)) if row else None


async def _rows(query: str, params=()) -> list[dict]:
    async with DB.execute(query, params) as cur:
        return [dict(zip(r.keys(), r)) for r in await cur.fetchall()]


# ------------------------------------------------------------------------------------------- passwords

N, R, P = 2 ** 14, 8, 1


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=N, r=R, p=P, dklen=32)
    return f"scrypt${N}${R}${P}${base64.b64encode(salt).decode()}${base64.b64encode(digest).decode()}"


def check_password(password: str, stored: str) -> bool:
    try:
        _, n, r, p, salt, digest = stored.split("$")
        got = hashlib.scrypt(password.encode(), salt=base64.b64decode(salt), n=int(n), r=int(r), p=int(p), dklen=32)
        return hmac.compare_digest(got, base64.b64decode(digest))
    except (ValueError, TypeError):
        return False


def password_problem(password: str) -> str | None:
    if len(password) < 10:
        return "Use a password of at least 10 characters."
    if len(password) > 200:
        return "Use a password of at most 200 characters."
    return None


def signup_allowed(email: str, domains: list[str]) -> bool:
    """Whether an address may register: any address when no domains are set, else one at a listed domain or a
    subdomain of one (a@vizru.com and a@in.vizru.com for vizru.com, not a@notvizru.com)."""
    if not domains:
        return True
    host = email.strip().lower().rpartition("@")[2]
    return any(host == d or host.endswith("." + d) for d in domains)


EMAIL = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,190}\.[^@\s]{2,}$")


def _sha(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


# ------------------------------------------------------------------------------------------- sessions

_attempts: dict[str, list[float]] = {}
WINDOW = 15 * 60


def _limited(*keys: str) -> bool:
    now = time.time()
    for key in keys:
        hits = [t for t in _attempts.get(key, []) if now - t < WINDOW]
        _attempts[key] = hits
        if len(hits) >= settings.LOGIN_ATTEMPTS:
            return True
    return False


def _failed(*keys: str) -> None:
    for key in keys:
        _attempts.setdefault(key, []).append(time.time())


def client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for", "").split(",")[0].strip()
    return forwarded or (request.client.host if request.client else "?")


async def _start_session(response: Response, request: Request, uid: int) -> None:
    token = secrets.token_urlsafe(32)
    now = time.time()
    await DB.execute("INSERT INTO sessions (token_hash, uid, created, expires, agent) VALUES (?,?,?,?,?)",
                     (_sha(token), uid, now, now + settings.SESSION_DAYS * 86400,
                      request.headers.get("user-agent", "")[:200]))
    await DB.execute("DELETE FROM sessions WHERE expires < ?", (now,))
    response.set_cookie(settings.COOKIE_NAME, token, max_age=settings.SESSION_DAYS * 86400, httponly=True,
                        secure=settings.COOKIE_SECURE, samesite="lax", path="/")


def _identity(row: dict) -> Identity:
    return Identity(uid=row["id"], email=row["email"], name=row["name"] or row["email"].split("@")[0], role=row["role"])


async def user(uid: int) -> Identity | None:
    row = await _one("SELECT * FROM users WHERE id=? AND disabled_at IS NULL", (uid,))
    return _identity(row) if row else None


async def from_request(request: Request) -> Identity | None:
    """The signed-in person: the session cookie, or an API key (Authorization: Bearer ...)."""
    header = request.headers.get("authorization", "")
    if header.lower().startswith("bearer "):
        return await from_api_key(header[7:].strip())
    token = request.cookies.get(settings.COOKIE_NAME, "")
    if not token:
        return None
    row = await _one("SELECT u.* FROM sessions s JOIN users u ON u.id=s.uid WHERE s.token_hash=? AND s.expires > ?"
                     " AND u.disabled_at IS NULL", (_sha(token), time.time()))
    return _identity(row) if row else None


async def from_api_key(key: str) -> Identity | None:
    if not key.startswith("at_") or len(key) > 100:
        return None
    row = await _one("SELECT u.*, k.id AS key_id FROM api_keys k JOIN users u ON u.id=k.uid WHERE k.key_hash=?"
                     " AND k.revoked_at IS NULL AND u.disabled_at IS NULL", (_sha(key),))
    if not row:
        return None
    await DB.execute("UPDATE api_keys SET last_used=? WHERE id=?", (time.time(), row["key_id"]))
    return _identity(row)


async def require(request: Request) -> Identity:
    who = await from_request(request)
    if not who:
        raise HTTPException(401, "Sign in first.")
    return who


def require_page(request: Request) -> None:
    """Keys, people and passwords are managed from the page only: an API key cannot make more keys or accounts."""
    if request.headers.get("authorization", "").lower().startswith("bearer "):
        raise HTTPException(403, "Use the page for this, not an API key.")


async def require_owner(request: Request) -> Identity:
    who = await require(request)
    if not who.is_owner:
        raise HTTPException(403, "Only the owner can do this.")
    return who


def same_site(request: Request) -> bool:
    """A write from a browser must come from this site (a form on another site cannot set a JSON body either)."""
    origin = request.headers.get("origin")
    if not origin:
        return True
    host = (request.headers.get("x-forwarded-host") or request.headers.get("host") or "").split(",")[0].strip()
    return origin.split("://", 1)[-1].rstrip("/") == host or (settings.PUBLIC_URL and origin == settings.PUBLIC_URL)


# ------------------------------------------------------------------------------------------- routes

class SetupIn(BaseModel):
    email: str = Field(max_length=254)
    password: str = Field(max_length=200)
    name: str = Field(default="", max_length=80)


class LoginIn(BaseModel):
    email: str = Field(max_length=254)
    password: str = Field(max_length=200)


class UserIn(BaseModel):
    email: str = Field(max_length=254)
    name: str = Field(default="", max_length=80)
    password: str = Field(max_length=200)


class PasswordIn(BaseModel):
    current: str = Field(default="", max_length=200)
    password: str = Field(max_length=200)


class KeyIn(BaseModel):
    label: str = Field(min_length=1, max_length=80)


def make_router() -> APIRouter:
    r = APIRouter(prefix="/api")

    @r.get("/auth/state")
    async def state(request: Request):
        who = await from_request(request)
        anyone = await _one("SELECT 1 AS x FROM users LIMIT 1")
        return {"signed_in": bool(who), "needs_owner": not anyone, "signup_open": settings.SIGNUP_OPEN,
                "signup_domains": settings.SIGNUP_DOMAINS if settings.SIGNUP_OPEN else [],
                "app": settings.APP_NAME}

    async def _create(email: str, password: str, name: str, role: str) -> dict:
        email = email.strip()
        if not EMAIL.match(email):
            raise HTTPException(400, "Enter a valid email address.")
        if problem := password_problem(password):
            raise HTTPException(400, problem)
        row = await _one("INSERT INTO users (email, name, role, password, created) VALUES (?,?,?,?,?)"
                         " ON CONFLICT DO NOTHING RETURNING id", (email, name.strip()[:80], role, hash_password(password),
                                                                    time.time()))
        if not row:
            raise HTTPException(409, "There is already an account with this email.")
        return row

    @r.post("/auth/setup")
    async def setup(body: SetupIn, request: Request, response: Response):
        """The first account: the owner. Refused once any account exists."""
        await DB.execute("SELECT pg_advisory_lock(hashtext('agent_teams_setup'))")
        try:
            if await _one("SELECT 1 AS x FROM users LIMIT 1"):
                raise HTTPException(409, "This app already has an owner. Sign in instead.")
            row = await _create(body.email, body.password, body.name, "owner")
        finally:
            await DB.execute("SELECT pg_advisory_unlock(hashtext('agent_teams_setup'))")
        await _start_session(response, request, row["id"])
        return {"ok": True}

    @r.post("/auth/signup")
    async def signup(body: SetupIn, request: Request, response: Response):
        if not settings.SIGNUP_OPEN:
            raise HTTPException(403, "Ask the owner to add you.")
        if not signup_allowed(body.email, settings.SIGNUP_DOMAINS):
            raise HTTPException(403, "Registration is open to vizru members only.")
        row = await _create(body.email, body.password, body.name, "member")
        await _start_session(response, request, row["id"])
        return {"ok": True}

    @r.post("/auth/login")
    async def login(body: LoginIn, request: Request, response: Response):
        ip, email = client_ip(request), body.email.strip().lower()
        if _limited("ip:" + ip, "email:" + email):
            raise HTTPException(429, "Too many attempts. Try again in a few minutes.")
        row = await _one("SELECT * FROM users WHERE lower(email)=? AND disabled_at IS NULL", (email,))
        if not row or not check_password(body.password, row["password"]):
            _failed("ip:" + ip, "email:" + email)
            raise HTTPException(401, "That email and password do not match.")
        await _start_session(response, request, row["id"])
        return {"ok": True}

    @r.post("/auth/logout")
    async def logout(request: Request, response: Response):
        token = request.cookies.get(settings.COOKIE_NAME, "")
        if token:
            await DB.execute("DELETE FROM sessions WHERE token_hash=?", (_sha(token),))
        response.delete_cookie(settings.COOKIE_NAME, path="/")
        return {"ok": True}

    @r.post("/me/password")
    async def change_password(body: PasswordIn, request: Request):
        who = await require(request)
        row = await _one("SELECT password FROM users WHERE id=?", (who.uid,))
        if not check_password(body.current, row["password"]):
            raise HTTPException(400, "The current password is not right.")
        if problem := password_problem(body.password):
            raise HTTPException(400, problem)
        await DB.execute("UPDATE users SET password=? WHERE id=?", (hash_password(body.password), who.uid))
        token = request.cookies.get(settings.COOKIE_NAME, "")
        await DB.execute("DELETE FROM sessions WHERE uid=? AND token_hash<>?", (who.uid, _sha(token)))
        return {"ok": True}

    # ---------------------------------------------------------------- people (owner)

    @r.get("/users")
    async def users(request: Request):
        require_page(request)
        await require_owner(request)
        return await _rows("SELECT id, email, name, role, created, disabled_at FROM users ORDER BY id")

    @r.post("/users", status_code=201)
    async def add_user(body: UserIn, request: Request):
        require_page(request)
        await require_owner(request)
        row = await _create(body.email, body.password, body.name, "member")
        return {"id": row["id"]}

    @r.patch("/users/{uid}")
    async def edit_user(uid: int, body: dict, request: Request):
        """Owner: reset a member's password ({"password"}) or turn the account off and on ({"disabled"})."""
        require_page(request)
        who = await require_owner(request)
        if uid == who.uid and "disabled" in body:
            raise HTTPException(400, "You cannot turn off your own account.")
        if "password" in body:
            if problem := password_problem(str(body["password"])):
                raise HTTPException(400, problem)
            await DB.execute("UPDATE users SET password=? WHERE id=?", (hash_password(str(body["password"])), uid))
            await DB.execute("DELETE FROM sessions WHERE uid=?", (uid,))
        if "disabled" in body:
            await DB.execute("UPDATE users SET disabled_at=? WHERE id=? AND role<>'owner'",
                             (time.time() if body["disabled"] else None, uid))
            await DB.execute("DELETE FROM sessions WHERE uid=?", (uid,))
        return {"ok": True}

    # ---------------------------------------------------------------- API keys

    @r.get("/keys")
    async def keys(request: Request):
        require_page(request)
        who = await require(request)
        return await _rows("SELECT id, label, prefix, created, last_used FROM api_keys WHERE uid=? AND revoked_at IS NULL"
                           " ORDER BY id", (who.uid,))

    @r.post("/keys", status_code=201)
    async def new_key(body: KeyIn, request: Request):
        require_page(request)
        who = await require(request)
        key = "at_" + secrets.token_urlsafe(32)
        row = await _one("INSERT INTO api_keys (uid, label, key_hash, prefix, created) VALUES (?,?,?,?,?) RETURNING id",
                         (who.uid, body.label.strip(), _sha(key), key[:9], time.time()))
        return {"id": row["id"], "key": key, "note": "Copy it now: it is not shown again."}

    @r.delete("/keys/{key_id}")
    async def revoke_key(key_id: int, request: Request):
        require_page(request)
        who = await require(request)
        await DB.execute("UPDATE api_keys SET revoked_at=? WHERE id=? AND uid=?", (time.time(), key_id, who.uid))
        return {"ok": True}

    return r
