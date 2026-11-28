from __future__ import annotations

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


@router.post("/login")
async def login(payload: LoginRequest, request: Request, response: Response) -> dict:
    settings = request.app.state.settings
    if not verify_password(payload.password, settings.admin_password):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="管理员密码错误",
        )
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
