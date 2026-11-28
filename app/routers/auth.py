from __future__ import annotations

import time
from collections import defaultdict

from fastapi import APIRouter, HTTPException, Request, Response, status

from app.auth import (
    SESSION_COOKIE_NAME,
    create_session_token,
    extract_token_from_request,
    verify_password,
    verify_session_token,
)
from app.models import LoginRequest

router = APIRouter(prefix="/api/auth", tags=["auth"])

MAX_LOGIN_FAILURES = 5
LOGIN_WINDOW_SECONDS = 300


def _get_client_ip(request: Request) -> str:
    real_ip = request.headers.get("X-Real-IP", "").strip()
    if real_ip:
        return real_ip
    xff = request.headers.get("X-Forwarded-For", "").strip()
    if xff:
        return xff.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def _get_failure_store(request: Request) -> dict[str, list[float]]:
    store = getattr(request.app.state, "login_failures", None)
    if store is None:
        store = defaultdict(list)
        request.app.state.login_failures = store
    return store


@router.post("/login")
async def login(payload: LoginRequest, request: Request, response: Response) -> dict:
    settings = request.app.state.settings
    ip = _get_client_ip(request)
    store = _get_failure_store(request)
    now = time.monotonic()
    recent = [ts for ts in store.get(ip, []) if now - ts < LOGIN_WINDOW_SECONDS]
    store[ip] = recent

    if len(recent) >= MAX_LOGIN_FAILURES:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="登录失败次数过多，请 5 分钟后再试",
        )

    if not verify_password(payload.password, settings.admin_password):
        store[ip].append(now)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="管理员密码错误",
        )

    store.pop(ip, None)
    token = create_session_token(settings.session_secret, settings.session_ttl_hours)
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=token,
        max_age=settings.session_ttl_hours * 3600,
        httponly=True,
        samesite="lax",
        secure=settings.cookie_secure,
    )
    return {"ok": True, "token": token}


@router.post("/logout")
async def logout(response: Response) -> dict:
    response.delete_cookie(key=SESSION_COOKIE_NAME)
    return {"ok": True}


@router.get("/me")
async def me(request: Request) -> dict:
    settings = request.app.state.settings
    token = extract_token_from_request(request)
    authenticated = bool(token and verify_session_token(token, settings.session_secret))
    return {"authenticated": authenticated}
