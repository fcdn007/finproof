"""Auth 接口：注册 / 登录 / 当前用户。"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, status

from app.api.deps import get_current_user, get_user_store
from app.core.security import create_access_token, get_password_hash, verify_password
from app.schemas.auth import LoginRequest, RegisterRequest, TokenResponse, UserRead

router = APIRouter(prefix="/auth", tags=["auth"])


@router.post("/register", response_model=UserRead, status_code=status.HTTP_201_CREATED)
def register(body: RegisterRequest, store: Any = Depends(get_user_store)) -> UserRead:
    """注册新账户。第一个注册的账户自动成为 admin。"""
    if store.get_by_email(body.email):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="该邮箱已注册")
    user = store.create(
        email=body.email,
        hashed_password=get_password_hash(body.password),
        full_name=body.full_name,
    )
    return _to_read(user)


@router.post("/login", response_model=TokenResponse)
def login(body: LoginRequest, store: Any = Depends(get_user_store)) -> TokenResponse:
    user = store.get_by_email(body.username.strip().lower())
    if user is None or not verify_password(body.password, user.hashed_password):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="邮箱或密码错误")
    if not user.is_active:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="账号已被禁用")
    return TokenResponse(access_token=create_access_token(user.id))


@router.get("/me", response_model=UserRead)
def me(user: Any = Depends(get_current_user)) -> UserRead:
    return _to_read(user)


def _to_read(user: Any) -> UserRead:
    return UserRead(
        id=user.id,
        email=user.email,
        full_name=user.full_name,
        role=user.role,
        is_active=user.is_active,
        created_at=user.created_at,
    )
