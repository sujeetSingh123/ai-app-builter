"""Token checks shared by the HTTP services.

Two kinds of callers exist:
  * Users, who send the JWT the auth service gave them at login
    (`Authorization: Bearer <token>`).
  * Other services, which send the shared INTERNAL_TOKEN in the
    `X-Internal-Token` header. Internal endpoints are never routed through
    the public web gateway, and this header is a second line of defence.
"""

import hmac
import os
import time
from typing import Any, Dict

import jwt
from fastapi import Header, HTTPException

JWT_SECRET = os.environ.get("JWT_SECRET", "dev-only-change-me")
JWT_ALGORITHM = "HS256"
JWT_TTL_SECONDS = int(os.environ.get("JWT_TTL_SECONDS", str(12 * 3600)))
INTERNAL_TOKEN = os.environ.get("INTERNAL_TOKEN", "dev-internal-token")


def issue_token(user_id: int, username: str) -> str:
    now = int(time.time())
    claims = {"sub": str(user_id), "username": username, "iat": now, "exp": now + JWT_TTL_SECONDS}
    return jwt.encode(claims, JWT_SECRET, algorithm=JWT_ALGORITHM)


def decode_token(token: str) -> Dict[str, Any]:
    return jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGORITHM])


def current_user(authorization: str = Header(default="")) -> Dict[str, Any]:
    """FastAPI dependency: returns {"id": int, "username": str} or raises 401."""
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise HTTPException(status_code=401, detail="missing bearer token")
    try:
        claims = decode_token(token)
    except jwt.PyJWTError:
        raise HTTPException(status_code=401, detail="invalid or expired token")
    return {"id": int(claims["sub"]), "username": claims["username"]}


def require_internal(x_internal_token: str = Header(default="")) -> None:
    """FastAPI dependency for service-to-service endpoints."""
    if not hmac.compare_digest(x_internal_token, INTERNAL_TOKEN):
        raise HTTPException(status_code=403, detail="internal endpoint")


def internal_headers() -> Dict[str, str]:
    return {"X-Internal-Token": INTERNAL_TOKEN}
