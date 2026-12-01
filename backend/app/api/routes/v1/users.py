"""用户管理接口（仅管理员）。"""
from __future__ import annotations

from typing import Any, List

from fastapi import APIRouter, Depends, HTTPException, status

from app.api.deps import get_user_store, require_admin
from app.core.security import get_password_hash
from app.schemas.auth import RegisterRequest, UserRead, UserUpdate

router = APIRouter(prefix="/users", tags=["users"], dependencies=[Depends(require_admin)])


@router.get("", response_model=List[UserRead])
def list_users(store: Any = Depends(get_user_store)) -> List[UserRead]:
    return [_to_read(u) for u in store.list()]


@router.post("", response_model=UserRead, status_code=status.HTTP_201_CREATED)
def create_user(body: RegisterRequest, store: Any = Depends(get_user_store)) -> UserRead:
    if store.get_by_email(body.email):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="该邮箱已注册")
    user = store.create(
        email=body.email,
        hashed_password=get_password_hash(body.password),
        full_name=body.full_name,
        role="user",
    )
    return _to_read(user)


@router.patch("/{user_id}", response_model=UserRead)
def update_user(user_id: str, body: UserUpdate, store: Any = Depends(get_user_store)) -> UserRead:
    if store.get_by_id(user_id) is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="用户不存在")
    user = store.update(
        user_id,
        is_active=body.is_active,
        role=body.role,
        full_name=body.full_name,
    )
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
