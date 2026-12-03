"""Auth service: user registration and login.

Passwords are hashed with scrypt (salted, memory-hard) and stored in the
`auth.users` table in PostgreSQL. A successful login returns a signed JWT
that the other services verify on their own, so they never need to call
back here.
"""

import base64
import hashlib
import hmac
import logging
import os
import re
import secrets
import time

import psycopg   
from fastapi import Depends, FastAPI, HTTPException
from fastapi.responses import JSONResponse
from psycopg_pool import ConnectionPool, PoolTimeout
from pydantic import BaseModel

from common.security import current_user, issue_token

log = logging.getLogger("auth")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")

DATABASE_URL = os.environ["AUTH_DATABASE_URL"]
USERNAME_RE = re.compile(r"^[A-Za-z0-9_.-]{3,40}$")
SCRYPT_N, SCRYPT_R, SCRYPT_P = 2 ** 14, 8, 1

app = FastAPI(title="auth")

@app.exception_handler(PoolTimeout)
@app.exception_handler(psycopg.OperationalError)
def database_unavailable(request, exc):
    """No writable PostgreSQL server right now (for example during failover)."""
    return JSONResponse(status_code=503, content={"detail": "database unavailable, try again shortly"})

# check: test each connection before handing it out, so connections to a
# PostgreSQL server that went away (failover to the replica) are replaced.
# timeout: with no writable server, answer an error in 5 s instead of 30.
pool = ConnectionPool(DATABASE_URL, min_size=1, max_size=5, open=False, timeout=5,
                      check=ConnectionPool.check_connection)


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P)
    salt_b64 = base64.b64encode(salt).decode()
    digest_b64 = base64.b64encode(digest).decode()
    return f"scrypt${SCRYPT_N}${SCRYPT_R}${SCRYPT_P}${salt_b64}${digest_b64}"


def check_password(password: str, stored: str) -> bool:
    try:
        _, n, r, p, salt, digest = stored.split("$")
        expected = base64.b64decode(digest)
        actual = hashlib.scrypt(password.encode(), salt=base64.b64decode(salt),
                                n=int(n), r=int(r), p=int(p))
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(actual, expected)


# A fixed hash to compare against when the username does not exist, so a
# failed login takes the same time either way.
_DUMMY_HASH = hash_password(secrets.token_hex(8))


@app.on_event("startup")
def startup() -> None:
    # Wait with plain connections: if pool.open(wait=True) times out,
    # psycopg_pool closes the pool for good and it can never be reopened.
    # (Docker Compose hid this by starting PostgreSQL first; Kubernetes
    # starts every pod at once.)
    for _ in range(60):
        try:
            psycopg.connect(DATABASE_URL, connect_timeout=5).close()
            break
        except psycopg.OperationalError as exc:  # database still starting
            log.info("waiting for PostgreSQL (%s)", exc)
            time.sleep(2)
    pool.open(wait=True, timeout=30)
    with pool.connection() as conn:
        # Several auth replicas may start at once, and concurrent
        # CREATE TABLE IF NOT EXISTS can still collide in PostgreSQL.
        # The lock is held until this transaction commits.
        conn.execute("SELECT pg_advisory_xact_lock(5150)")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS auth.users (
                id SERIAL PRIMARY KEY,
                username TEXT NOT NULL UNIQUE,
                password_hash TEXT NOT NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT now()
            )
            """
        )


class Credentials(BaseModel):
    username: str
    password: str


@app.get("/health")
def health():
    return {"ok": True}


@app.post("/register", status_code=201)
def register(body: Credentials):
    if not USERNAME_RE.match(body.username):
        raise HTTPException(400, "username must be 3-40 letters, digits, '_', '.' or '-'")
    if len(body.password) < 8:
        raise HTTPException(400, "password must be at least 8 characters")
    try:
        with pool.connection() as conn:
            row = conn.execute(
                "INSERT INTO auth.users (username, password_hash) VALUES (%s, %s) RETURNING id",
                (body.username, hash_password(body.password)),
            ).fetchone()
    except psycopg.errors.UniqueViolation:
        raise HTTPException(409, "username is taken")
    log.info("registered user %s", body.username)
    return {"id": row[0], "username": body.username}


@app.post("/login")
def login(body: Credentials):
    with pool.connection() as conn:
        row = conn.execute(
            "SELECT id, password_hash FROM auth.users WHERE username = %s", (body.username,)
        ).fetchone()
    if row is None:
        check_password(body.password, _DUMMY_HASH)
        raise HTTPException(401, "wrong username or password")
    if not check_password(body.password, row[1]):
        raise HTTPException(401, "wrong username or password")
    return {"token": issue_token(row[0], body.username), "user": {"id": row[0], "username": body.username}}


@app.get("/me")
def me(user=Depends(current_user)):
    return user
