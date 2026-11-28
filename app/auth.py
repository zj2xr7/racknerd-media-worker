from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from fastapi import HTTPException, Request, status

SESSION_COOKIE_NAME = "mw_session"


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(data: str) -> bytes:
    padding = "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode(data + padding)


def verify_password(candidate: str, expected: str) -> bool:
    if not expected:
        return False
    return hmac.compare_digest(candidate.encode("utf-8"), expected.encode("utf-8"))


def create_session_token(secret: str, ttl_hours: int = 168) -> str:
    payload = {
        "sub": "admin",
        "exp": int(time.time()) + ttl_hours * 3600,
    }
    raw_payload = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    encoded_payload = _b64url_encode(raw_payload)
    sig = hmac.new(
        secret.encode("utf-8"),
        encoded_payload.encode("ascii"),
        hashlib.sha256,
    ).digest()
    return f"{encoded_payload}.{_b64url_encode(sig)}"


def verify_session_token(token: str, secret: str) -> bool:
    if not token or "." not in token:
        return False
    parts = token.split(".", 1)
    if len(parts) != 2:
        return False
    encoded_payload, encoded_sig = parts
    expected_sig = hmac.new(
        secret.encode("utf-8"),
        encoded_payload.encode("ascii"),
        hashlib.sha256,
    ).digest()
    try:
        actual_sig = _b64url_decode(encoded_sig)
        if not hmac.compare_digest(actual_sig, expected_sig):
            return False
        payload = json.loads(_b64url_decode(encoded_payload).decode("utf-8"))
    except Exception:
        return False

    if payload.get("sub") != "admin":
        return False
    exp = payload.get("exp", 0)
    return isinstance(exp, int) and exp > int(time.time())


def extract_token_from_request(request: Request) -> str | None:
    cookie_token = request.cookies.get(SESSION_COOKIE_NAME)
    if cookie_token:
        return cookie_token
    auth_header = request.headers.get("Authorization", "")
    if auth_header.startswith("Bearer "):
        return auth_header[7:].strip()
    return None


def require_auth(request: Request) -> str:
    settings = request.app.state.settings
    token = extract_token_from_request(request)
    if not token or not verify_session_token(token, settings.session_secret):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="未登录或登录已过期，请先登录",
        )
    return "admin"
